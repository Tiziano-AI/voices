/** Where an element sat on screen before something it does not control changed the page above it. */
export interface Place {
  element: Element;
  top: number;
}

export function placeOf(element: Element | null | undefined): Place | null {
  return element ? { element, top: element.getBoundingClientRect().top } : null;
}

function scrollerOf(element: Element): Element | null {
  for (let node = element.parentElement; node; node = node.parentElement) {
    if (node.scrollHeight > node.clientHeight && /auto|scroll/.test(getComputedStyle(node).overflowY)) {
      return node;
    }
  }
  return document.scrollingElement;
}

/**
 * Keeps what the person was looking at still after `added` appeared above it out of their view, so a field
 * they are typing in does not jump away (WebKit has no scroll anchoring to do this). When `added` is in
 * view it explains the move, and nothing is scrolled.
 */
export function holdPlace(place: Place | null, added: Element | null): void {
  if (!place?.element.isConnected || !added) {
    return;
  }
  const scroller = scrollerOf(place.element);
  const viewTop = scroller === document.scrollingElement ? 0 : (scroller?.getBoundingClientRect().top ?? 0);
  if (!scroller || added.getBoundingClientRect().top >= viewTop) {
    return;
  }
  const shift = place.element.getBoundingClientRect().top - place.top;
  if (Math.abs(shift) >= 1) {
    scroller.scrollTop += shift;
  }
}
