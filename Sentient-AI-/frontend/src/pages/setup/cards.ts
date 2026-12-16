/**
 * The setup chat's step cards as the AI may name them, and the parser that pulls the tags out of a
 * reply ("[[card:google]]", "[[card:sign_in:opentable.com,amazon.com]]").
 *
 * Why it exists: in first-run setup the AI only PROPOSES a step. A tag names one of a fixed list of
 * cards; the card itself (its words, its button, what the button does) is code, and so is the check
 * that ticks it off. Unknown tags are dropped, a site list keeps only plain site names, and a tag
 * still arriving mid-stream is hidden rather than shown as raw text. Mirrors CARDS in the backend's
 * services/agent/setup_chat.py.
 */

export const CARD_IDS = ["google", "watch_email", "test_email", "sign_in", "texts", "use_browser"] as const;
export type CardId = (typeof CARD_IDS)[number];

export interface ProposedCard {
  id: CardId;
  /** sign_in only: the sites the AI suggested, plain names; the owner can edit them. */
  sites: string[];
}

const TAG = /\[\[card:([a-z_]+)(?::([^\]\n]{0,300}))?\]\]/g;
// The backend's _SITE_RE: a bare site name, never a path, port or address.
const SITE = /^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;

export function plainSites(raw: string): string[] {
  return raw
    .split(/[\s,]+/)
    .map((s) => s.trim().toLowerCase().replace(/^https?:\/\//, "").replace(/\/$/, ""))
    .filter((s) => SITE.test(s))
    .slice(0, 5);
}

/** The reply's text without its tags, and the known cards it named, each once, in order. */
export function parseReply(content: string): { text: string; cards: ProposedCard[] } {
  const cards: ProposedCard[] = [];
  const text = content
    .replace(TAG, (_tag, id: string, args?: string) => {
      if ((CARD_IDS as readonly string[]).includes(id) && !cards.some((c) => c.id === id)) {
        cards.push({ id: id as CardId, sites: id === "sign_in" && args ? plainSites(args) : [] });
      }
      return "";
    })
    // A tag still streaming in ("[[card:goo") is not shown half-written.
    .replace(/\[\[[^\]\n]*$/, "")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
  return { text, cards };
}
