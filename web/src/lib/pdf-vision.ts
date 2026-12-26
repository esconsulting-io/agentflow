import { modelOptionLabel } from './model-display.ts';

export interface PdfVision {
  model: string;
  automatic: string | null;
  choices: {id:string;name:string;provider:string}[];
}

export function preferredVisionModel(settings: PdfVision) {
  const id = settings.model === 'auto' ? settings.automatic : settings.model;
  return settings.choices.find(choice => choice.id === id)?.id ?? '';
}

export function visionOptions(settings: PdfVision) {
  const choices = settings.choices.map(choice => ({value:choice.id,label:modelOptionLabel(choice)}));
  const automatic = choices.find(choice => choice.value === settings.automatic);
  const options = [
    {value:'auto',label:'Automatic — '+(automatic?.label ?? 'No eligible model')},
    {value:'native-only',label:'No default model'},
    ...choices,
  ];
  if (!options.some(option => option.value === settings.model))
    options.unshift({value:settings.model,label:'Unavailable ('+settings.model+')'});
  return options;
}
