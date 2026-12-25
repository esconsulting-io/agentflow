export interface PdfVision {
  model: string;
  automatic: string | null;
  choices: {id:string;name:string;provider:string}[];
}

export function visionOptions(settings: PdfVision, inherit = false) {
  const choices = settings.choices.map(({id,name,provider}) => ({value:id,label:name+' ('+provider+')'}));
  const label = (id:string) => choices.find(choice=>choice.value===id)?.label ?? 'Unavailable ('+id+')';
  const automatic = settings.automatic === null ? 'Document text only' : label(settings.automatic);
  const options = [
    {value:'auto',label:'Automatic — '+automatic},
    {value:'native-only',label:'Document text only'},
    ...choices,
  ];
  const saved = options.find(option=>option.value===settings.model);
  if (inherit) options.unshift({value:'workspace',label:'Use workspace default — '+(saved?.label ?? label(settings.model))});
  else if (!saved) options.unshift({value:settings.model,label:label(settings.model)});
  return options;
}
