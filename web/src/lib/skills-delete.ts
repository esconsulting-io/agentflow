export class SkillsMissingError extends Error {}
export class SkillsDeleteError extends Error {
 readonly outcome:'rejected'|'unknown';
 constructor(message:string,outcome:'rejected'|'unknown'){super(message);this.outcome=outcome;}
}
