import {mergeConfig,type ViteDevServer} from 'vite';
import base from './vite.config.ts';
import worker from '../../src/worker.ts';
import {localPort} from './local-origin.ts';
export default mergeConfig(base,{plugins:[{name:'usage-preview-runtime',enforce:'pre',configureServer(server:ViteDevServer){server.middlewares.use('/api/runtime-config',async(request,response,next)=>{const review=request.headers.host===`localhost:${localPort}`;if(!review){next();return;}const result=await worker.fetch(new Request('https://preview.invalid/api/runtime-config'),{APP_PREVIEW_MODE:'true'});response.writeHead(result.status,Object.fromEntries(result.headers));response.end(await result.text());});}}]});
