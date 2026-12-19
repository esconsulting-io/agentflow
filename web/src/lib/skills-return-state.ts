const queries=new Map<string,string>();
export const skillsCatalogQuery=(key:string)=>queries.get(key)??'';
export function retainSkillsCatalogQuery(key:string,value:string){queries.set(key,value);}
