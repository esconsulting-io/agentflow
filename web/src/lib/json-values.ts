
export type JsonValue=null|boolean|number|string|JsonValue[]|{[key:string]:JsonValue};
export function jsonValue(value:unknown):JsonValue {
 if(value===null||typeof value==='string'||typeof value==='boolean')return value;
 if(typeof value==='number'&&Number.isFinite(value))return value;
 if(Array.isArray(value))return value.map(jsonValue);
 if(value&&typeof value==='object'&&Object.getPrototypeOf(value)===Object.prototype)return Object.fromEntries(Object.entries(value).map(([key,item])=>[key,jsonValue(item)]));
 throw Error('Invalid JSON configuration.');
}
export function jsonObject(value:unknown):Record<string,JsonValue>{
 const parsed=jsonValue(value);if(!parsed||typeof parsed!=='object'||Array.isArray(parsed))throw Error('Invalid JSON configuration object.');return parsed;
}
