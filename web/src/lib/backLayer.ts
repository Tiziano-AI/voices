import { useEffect, useRef } from 'react';

/**
 * Lets the browser's Back button (or a phone's back swipe) close the open dialog or drawer instead of
 * leaving the Studio. Each open layer owns one history entry above the page's own.
 *
 * The rule is one comparison: the depth written in the current history entry should equal the number of
 * open layers. When the person moves through history, the layers follow (Back asks the top layer to
 * close; Forward onto a closed layer's entry is undone). When a layer opens or closes by itself, history
 * follows (an entry is added or stepped off).
 *
 * Only a layer opening adds entries, on the person's own click. Answering a move through history only
 * steps between the entries already there: a layer that refuses Back is returned to by stepping forward
 * onto the entry just left. Chrome lets its Back button skip every entry of a page that adds one without
 * a fresh click, so re-adding the refused layer's entry would send the next Back straight out of the Studio.
 */
interface Layer {
  /** Asked when Back is pressed; answers whether the layer closes. */
  onBack: () => boolean;
}

/** Marks this page load's entries: one left by an earlier load, kept across a reload, counts as no layer. */
const LOAD = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
/**
 * How long a step of this module may take to arrive. A browser may drop it for a move of the person's
 * own (WebKit keeps only one of two queued traversals); past this, history is read again and settled.
 */
const STEP_LOST_MS = 1000;
const layers: Layer[] = [];
/** The deepest entry this page load added. The entries between the current one and it are there to step onto. */
let deepest = 0;
/** The step this module took whose `popstate` has not arrived yet: the depth it lands on. */
let pending: { to: number; timer: number } | null = null;
let settleQueued = false;
let listening = false;

function depthOf(state: unknown): number {
  if (typeof state !== 'object' || state === null) {
    return 0;
  }
  const { voicesLayers, voicesLoad } = state as { voicesLayers?: unknown; voicesLoad?: unknown };
  return voicesLoad === LOAD && typeof voicesLayers === 'number' ? voicesLayers : 0;
}

function step(from: number, to: number): void {
  const timer = window.setTimeout(() => {
    pending = null;
    settle(true);
  }, STEP_LOST_MS);
  pending = { to, timer };
  window.history.go(to - from);
}

/**
 * Brings history in line with the open layers. `mayAdd` is false when answering a move through history:
 * then the layers' entries are stepped back onto while they are still there, rather than added again.
 */
function settle(mayAdd: boolean): void {
  settleQueued = false;
  if (pending) {
    return; // A step of ours is under way; its `popstate` settles again.
  }
  const depth = depthOf(window.history.state);
  const open = layers.length;
  if (depth > open) {
    step(depth, open);
    return;
  }
  if (depth < open && !mayAdd && deepest > depth) {
    step(depth, Math.min(open, deepest));
    return;
  }
  for (let next = depth + 1; next <= open; next += 1) {
    window.history.pushState({ voicesLayers: next, voicesLoad: LOAD }, '');
    deepest = next;
  }
}

/**
 * Settles once the current task's opens and closes are all in. A layer that closes and opens again at
 * once (React's development double-mount, or a dialog handing over to a drawer) then keeps the one entry.
 */
function settleSoon(): void {
  if (!settleQueued) {
    settleQueued = true;
    queueMicrotask(() => settle(true));
  }
}

/** Asks a layer to close on Back. One that throws stays open, so it keeps its entry and the page stays usable. */
function closesOnBack(layer: Layer): boolean {
  try {
    return layer.onBack();
  } catch (error) {
    reportError(error);
    return false;
  }
}

function handlePopState(event: PopStateEvent): void {
  const depth = depthOf(event.state);
  if (pending) {
    window.clearTimeout(pending.timer);
    const ours = pending.to === depth;
    pending = null;
    if (ours) {
      settle(false);
      return;
    }
    // The person's own Back or Forward arrived instead, and the browser dropped this module's step for it.
  }
  // Back: close from the top down to the entry reached. A layer that refuses stays, and so do those under it.
  while (layers.length > depth && closesOnBack(layers[layers.length - 1])) {
    layers.pop();
  }
  // Steps forward onto the entry of a layer that refused, or back off a closed layer's entry reached by Forward.
  settle(false);
}

/** Opens one layer and returns the function that closes it. */
function openBackLayer(onBack: () => boolean): () => void {
  if (!listening) {
    window.addEventListener('popstate', handlePopState);
    listening = true;
  }
  const layer: Layer = { onBack };
  layers.push(layer);
  settleSoon();
  return () => {
    const index = layers.indexOf(layer);
    if (index === -1) {
      return; // Back already closed it.
    }
    layers.splice(index, 1);
    settleSoon();
  };
}

/** While `open`, Back calls `onBack` instead of leaving the page; `onBack` answers whether the layer closed. */
export function useBackLayer(open: boolean, onBack: () => boolean): void {
  const onBackRef = useRef(onBack);
  useEffect(() => {
    onBackRef.current = onBack;
  });
  useEffect(() => {
    if (!open) {
      return;
    }
    return openBackLayer(() => onBackRef.current());
  }, [open]);
}
