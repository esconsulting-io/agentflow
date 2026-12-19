import { ref, watch } from "vue";

export function useTruncatedTitle(title: () => string | undefined) {
  const titleText = ref<HTMLElement | null>(null);
  const titleTruncated = ref(false);

  watch([titleText, title], ([element], _previous, onCleanup) => {
    if (!element) {
      titleTruncated.value = false;
      return;
    }

    const measure = () => { titleTruncated.value = element.scrollWidth > element.clientWidth; };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    const fonts = element.ownerDocument.fonts;
    fonts.addEventListener("loadingdone", measure);
    onCleanup(() => {
      observer.disconnect();
      fonts.removeEventListener("loadingdone", measure);
    });
  }, { flush: "post" });

  return { titleText, titleTruncated };
}
