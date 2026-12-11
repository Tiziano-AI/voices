/** The tab an arrow, Home or End key moves to among those that can be chosen, or null for any other key. */
export function tabAfterKey<Tab>(key: string, current: Tab, choosable: readonly Tab[]): Tab | null {
  const at = choosable.indexOf(current);
  switch (key) {
    case 'ArrowRight':
    case 'ArrowDown':
      return choosable[(at + 1) % choosable.length] ?? null;
    case 'ArrowLeft':
    case 'ArrowUp':
      return choosable[(at - 1 + choosable.length) % choosable.length] ?? null;
    case 'Home':
      return choosable[0] ?? null;
    case 'End':
      return choosable.at(-1) ?? null;
    default:
      return null;
  }
}
