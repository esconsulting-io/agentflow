export function addSkillsAuthoringFile(files:Record<string,string>):{files:Record<string,string>;path:string}{
 let index=1,path='references/new-file.md';while(Object.hasOwn(files,path))path=`references/new-file-${++index}.md`;
 return{files:{...files,[path]:''},path};
}
export function renameSkillsAuthoringFile(files:Record<string,string>,path:string,nextPath:string):Record<string,string>{
 if(!Object.hasOwn(files,path)||!nextPath.trim()||nextPath===path||Object.hasOwn(files,nextPath))return files;
 return Object.fromEntries([...Object.entries(files).filter(([key])=>key!==path),[nextPath,files[path]!]]);
}
