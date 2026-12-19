import { chatFilePreviewKind } from './chat-file-preview-kind.ts';

export type FileProcessing='processing'|'ready'|'unavailable';
export interface WorkspaceFile {id:string;name:string;type:string;size:number;uploadedAt:string|null;processing:FileProcessing;error:string|null;truncated:boolean}
export interface FilesQuery {query:string;type:string;size:''|'small'|'medium'|'large';offset:number}
export interface WorkspaceFileDetail {file:WorkspaceFile;text:string|null}
export type WorkspaceFileIdentity=Pick<WorkspaceFile,'id'|'name'|'type'|'size'>;
export interface WorkspaceUploadPolicy {maxBytes:number;maxFiles:number}
export interface WorkspaceFilesRepository {
 readonly key:string;
 list(query:FilesQuery,signal:AbortSignal):Promise<{files:WorkspaceFile[];total:number;offset:number}>;
 read(id:string,signal:AbortSignal):Promise<WorkspaceFileDetail|null>;
 download(file:WorkspaceFile,signal:AbortSignal):Promise<Uint8Array>;
 policy(signal:AbortSignal):Promise<WorkspaceUploadPolicy>;
 inspect(id:string,signal:AbortSignal):Promise<WorkspaceFileIdentity|null>;
 upload(file:File,signal:AbortSignal):Promise<WorkspaceFile>;
 remove(file:WorkspaceFileIdentity,signal:AbortSignal):Promise<void>;
 retire():void;
}
export class FilesSessionChangedError extends Error {constructor(){super('The original Files session ended. Reopen the workspace.');}}
export class FilesWriteError extends Error {readonly kind:'rejected'|'uncertain';constructor(kind:'rejected'|'uncertain'){super(kind);this.kind=kind;}}
export const workspaceFilesPageSize=25;
export const workspaceFileTypes=['.txt','.pdf','.csv','.docx','.pptx','.xls','.xlsx','.json','.jpg','.jpeg','.png','.webp','.html','.md','.mp4','.webm','.mp3','.wav','.ogg','.m4a','.vtt'] as const;
export function workspaceFilePreviewKind(file: Pick<WorkspaceFile, 'name' | 'type'>) {
  if (/\.vtt$/i.test(file.name) || /^\.vtt$/i.test(file.type)) return 'text';
  const type = file.type.split(';', 1)[0]?.trim().toLowerCase() ?? '';
  return chatFilePreviewKind(file.name, '')
    ?? (type.includes('/') ? chatFilePreviewKind('', type) : chatFilePreviewKind(type, ''));
}
export function workspaceFileSize(size:number){return size<1024?`${size} B`:size<1024*1024?`${Math.round(size/102.4)/10} KB`:`${Math.round(size/104857.6)/10} MB`;}
