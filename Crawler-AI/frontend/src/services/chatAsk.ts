/**
 * chatAsk: hands a task from another page to Chat ("Have Crawler get it" on Security ▸ Service
 * keys). The text waits in sessionStorage, never in the URL, so no link can start a task in
 * someone's Chat; Chat sends it once, on a new thread, and forgets it.
 */

const KEY = "crawler.chat.ask";

export function askInChat(text: string): void {
  try {
    sessionStorage.setItem(KEY, text);
  } catch {
    /* storage is off: Chat simply opens */
  }
}

export function pendingChatAsk(): string | null {
  try {
    return sessionStorage.getItem(KEY);
  } catch {
    return null;
  }
}

export function forgetChatAsk(): void {
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    /* nothing to forget */
  }
}
