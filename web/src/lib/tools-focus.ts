export function toolsActiveElement(origin:Element|null=document.activeElement):HTMLElement|null{
 let active:Element|null=origin;while(active?.shadowRoot?.activeElement)active=active.shadowRoot.activeElement;return active instanceof HTMLElement?active:null;
}
function closestOwner(target:Element,selector:string):Element|null{
 let element:Element|null=target;while(element){const found=element.closest(selector);if(found)return found;const root=element.getRootNode();element=root instanceof ShadowRoot?root.host:null;}return null;
}
export function toolsLeaveReturnTarget(origin:HTMLElement|null=toolsActiveElement()):HTMLElement|null{
 origin=toolsActiveElement(origin);
 const tab=origin?.closest('[role="tab"]');if(tab&&tab.getAttribute('aria-selected')!=='true'){const accepted=closestOwner(tab,'acorn-tabs')?.querySelector('[role="tab"][aria-selected="true"]');if(accepted instanceof HTMLElement)return accepted;}return origin;
}
export async function settleToolsFocus(target:HTMLElement|null|undefined,recover:boolean,current:()=>boolean,ownedFallbacks:readonly (HTMLElement|null|undefined)[]=[]){
 if(!recover)return;await new Promise<void>(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve())));
 if(!current()||!target?.isConnected||!target.getClientRects().length||target.matches(':disabled')||target.closest('[inert]'))return;
 const active=document.activeElement,split=closestOwner(target,'acorn-split-layout'),panel=closestOwner(target,'[data-acorn-tabs-panel]');
 // A closed native popover can retain its hidden control until a later
 // frame. Its shadow-root return target needs this owned handoff before blur.
 const confirmation=active?.closest('acorn-confirmation-dialog') as (HTMLElement&{finalFocusElement?:HTMLElement|null})|null;
 const returningFromConfirmation=confirmation&&!confirmation.hasAttribute('open')&&confirmation.finalFocusElement===target;
 if(active===document.body||active===target||active===panel||returningFromConfirmation||ownedFallbacks.some(element=>element===active)||active===split&&split?.shadowRoot?.activeElement?.getAttribute('role')==='group')target.focus({preventScroll:true});
}

export type PrepareToolsCloseFocus = (
  launcher: () => HTMLElement | null | undefined,
  current: () => boolean,
  preserve?: HTMLElement | null,
) => (() => Promise<void>) | undefined;

export function focusConfirmationCancel(event: FocusEvent) {
  const surface = event.currentTarget;
  if (!(surface instanceof HTMLElement)) return;
  const cancel = surface.querySelector<HTMLButtonElement>("[data-acorn-confirmation-dialog-cancel]");
  void settleToolsFocus(cancel, true, () => surface.closest("acorn-confirmation-dialog[open]") !== null, [surface]);
}

export const prepareToolsCloseFocus: PrepareToolsCloseFocus = (launcher, current, preserve) => {
  if (!preserve) launcher()?.focus({ preventScroll: true });
  return () => {
    const target = launcher();
    return settleToolsFocus(preserve ?? target, true, current, preserve ? [target] : []);
  };
};
