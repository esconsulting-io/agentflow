import {type createClient, downloadArtifactApiV1ArtifactsArtifactIdDownloadGet, downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet} from '@es-agentflow/sdk';
import { artifactRecord, podcastAsset, savedArtifactFile } from './chat-artifact-data.js';
import type { ChatMediaAdapter } from './chat-native-artifact.js';
import type { ChatArtifact } from './live-chat.js';
import { mediaReadError, retryRead } from './read-recovery.js';

type Format = 'pdf'|'docx'|'xlsx';
type CoreClient = ReturnType<typeof createClient>;
type HostDownloads = {
  artifacts:{download(id:string, options:{format:Format}):Promise<Uint8Array>};
  attachments:{download(id:string, options:{artifact_id:string}):Promise<Uint8Array>};
};
type ArtifactClient = CoreClient|HostDownloads;
type SdkArtifact = {id:string; artifact_type:string|null; content:unknown};
type ReadArtifact = <T>(signal:AbortSignal, read:(client:ArtifactClient,artifact:SdkArtifact)=>Promise<T>)=>Promise<T>;

async function exportBytes(client:ArtifactClient,id:string,format:Format,signal:AbortSignal){
  if ('artifacts' in client) return client.artifacts.download(id,{format});
  const {data}=await downloadArtifactApiV1ArtifactsArtifactIdDownloadGet({client,path:{artifact_id:id},query:{format},signal,parseAs:'blob',throwOnError:true});
  if (!(data instanceof Blob)) throw Error('Artifact export did not return a file.');
  return new Uint8Array(await data.arrayBuffer());
}

async function attachmentBytes(client:ArtifactClient,id:string,artifactId:string,signal:AbortSignal){
  if ('attachments' in client) return client.attachments.download(encodeURIComponent(id),{artifact_id:artifactId});
  const {data}=await downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet({client,path:{file_id:id},query:{artifact_id:artifactId},signal,parseAs:'blob',throwOnError:true});
  return new Uint8Array(await data.arrayBuffer());
}

export function chatArtifactDownload(
  id: string, type: string, original: Record<string, unknown>, authorize: ReadArtifact,
): ChatArtifact['download'] {
  const fileId = type === 'saved_file' || type === 'generated_image' ? savedArtifactFile(type, original)?.id : undefined;
  if (type !== 'report' && type !== 'spreadsheet' && !fileId) return undefined;
  return (format, signal) => authorize(signal, async (sdk, artifact) => {
    if (artifact.id !== id || artifact.artifact_type !== type) throw Error('Artifact identity changed.');
    const content = artifactRecord(artifact.content);
    if (type === 'report') {
      if ((format !== 'pdf' && format !== 'docx') || typeof content.content !== 'string' || !content.content.trim()) {
        throw Error('The saved report is unavailable for export.');
      }
      const bytes = await exportBytes(sdk,id,format,signal);
      signal.throwIfAborted();
      return new Blob([new Uint8Array(bytes)], { type: format === 'pdf' ? 'application/pdf' : 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' });
    }
    if (type === 'spreadsheet') {
      const sheets = artifactRecord(content.calculation).sheets;
      if (format !== 'xlsx' || !Array.isArray(sheets) || !sheets.length) throw Error('The saved workbook is unavailable for export.');
      const bytes = await exportBytes(sdk,id,format,signal);
      signal.throwIfAborted();
      return new Blob([new Uint8Array(bytes)], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
    }
    const file = savedArtifactFile(type, content);
    if (format || !file || file.id !== fileId) throw Error('The saved file changed.');
    const bytes = await attachmentBytes(sdk,file.id,id,signal);
    signal.throwIfAborted();
    return new Blob([new Uint8Array(bytes)], { type: file.mime });
  });
}

export function podcastBlob(bytes: Uint8Array, filename: string) {
  const extension = filename.split('.').at(-1)?.toLowerCase() ?? '';
  const types: Record<string, string> = { mp3: 'audio/mpeg', wav: 'audio/wav', ogg: 'audio/ogg', m4a: 'audio/mp4', aac: 'audio/aac', flac: 'audio/flac' };
  return new Blob([new Uint8Array(bytes)], { type: types[extension] ?? '' });
}

export function chatPodcastAsset(id: string, authorize: ReadArtifact): NonNullable<ChatMediaAdapter['resolveAsset']> {
  return async request => {
    if (request.context.id !== id) throw Error('Artifact selection changed.');
    return retryRead(signal => authorize(signal, async (sdk, artifact) => {
      if (artifact.id !== id || artifact.artifact_type !== 'podcast_episode') throw Error('Artifact identity changed.');
      const asset = podcastAsset(artifactRecord(artifact.content));
      if (!asset || request.asset.id !== asset.id) throw Error('The saved audio changed. Reopen the episode.');
      const bytes = await attachmentBytes(sdk,asset.id,id,signal);
      signal.throwIfAborted();
      return podcastBlob(bytes, asset.filename);
    }), request.signal).catch(error => {
      request.signal.throwIfAborted();
      throw mediaReadError(error, 'audio');
    });
  };
}

export function savedChatArtifactReads(id: string, type: string, content: unknown, authorize: ReadArtifact): Pick<ChatArtifact, 'download' | 'media'> {
  return {
    download: type === 'saved_file' || type === 'generated_image' ? chatArtifactDownload(id, type, artifactRecord(content), authorize) : undefined,
    media: type === 'podcast_episode' ? { resolveAsset: chatPodcastAsset(id, authorize) } : undefined,
  };
}
