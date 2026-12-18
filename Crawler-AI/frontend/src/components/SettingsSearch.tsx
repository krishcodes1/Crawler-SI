/**
 * Settings search: one box that finds any setting on any Settings tab. Each permission switch is a
 * result with its own on/off switch, so a common change takes no navigation at all; every other
 * section (Telegram, password, the AI model…) is a result that opens its tab and shows it.
 *
 * Why it exists: the owner found Settings hard to get around ("no way to search settings"): about
 * fifty switches in folding categories across five tabs.
 */

import { Search, X, ChevronRight } from "lucide-react";
import Switch from "@/components/Switch";
import { categoryOfKey, summaryOf, type CategoryId } from "@/components/capabilityGroups";
import type { CapabilityStatus } from "@/types";

export type SettingsTab = "permissions" | "approvals" | "account" | "ai" | "data";

/** Where a result leads: a tab, and on Permissions the category or switch to show. */
export interface SettingsTarget {
  tab: SettingsTab;
  category?: CategoryId;
  capability?: string;
  /** The element id of the section to bring into view on that tab. */
  anchor?: string;
}

interface Section {
  label: string;
  hint: string;
  words: string;
  target: SettingsTarget;
  ownerOnly?: boolean;
}

// Every section that is not a permission switch. Their anchors are the section ids in Settings.tsx.
const SECTIONS: Section[] = [
  {
    label: "Protection level",
    hint: "Cautious, Balanced or Hands-off: sets many switches at once",
    words: "level cautious balanced hands off preset safety",
    target: { tab: "permissions" },
  },
  {
    label: "Payment card",
    hint: "The card Crawler pays with, and its spending limits",
    words: "card credit debit pay purchase buy money vault",
    target: { tab: "permissions", category: "money" },
    ownerOnly: true,
  },
  {
    label: "App approvals and low-risk grants",
    hint: "Apps you let Crawler use for a week, and what you allowed without asking",
    words: "app approvals grants allowed weekly revoke",
    target: { tab: "permissions", category: "apps" },
  },
  {
    label: "Tutor locks",
    hint: "Lock study help to tutoring for an account or course",
    words: "tutor lock study course homework",
    target: { tab: "permissions", category: "learning" },
    ownerOnly: true,
  },
  {
    label: "How often Crawler asks you",
    hint: "Just do it, Small changes OK, or Ask me first",
    words: "ask approve approval confirm tier permission just do it small changes ask me first rate limit",
    target: { tab: "approvals", anchor: "settings-asking" },
  },
  {
    label: "Telegram",
    hint: "Get approval requests and chat with Crawler on your phone",
    words: "telegram phone bot token link chat notifications approvals",
    target: { tab: "approvals", anchor: "settings-telegram" },
  },
  {
    label: "Name and email",
    hint: "Your account details",
    words: "name email profile account",
    target: { tab: "account", anchor: "settings-profile" },
  },
  {
    label: "Change password",
    hint: "Set a new password for this account",
    words: "password change reset login",
    target: { tab: "account", anchor: "settings-password" },
  },
  {
    label: "Sign out",
    hint: "Sign out of Crawler on this device",
    words: "sign out log out logout",
    target: { tab: "account", anchor: "settings-signout" },
  },
  {
    label: "AI model",
    hint: "Which AI Crawler thinks with (Anthropic, OpenAI, Ollama…)",
    words: "ai model llm provider anthropic claude openai gpt gemini ollama api key",
    target: { tab: "ai", anchor: "settings-model" },
  },
  {
    label: "Export everything",
    hint: "Download all the data Crawler keeps about you",
    words: "export download data backup gdpr",
    target: { tab: "data", anchor: "settings-export" },
  },
  {
    label: "Delete account",
    hint: "Remove your account and everything in it",
    words: "delete remove account erase data",
    target: { tab: "data", anchor: "settings-delete" },
  },
];

const TAB_NAMES: Record<SettingsTab, string> = {
  permissions: "Permissions",
  approvals: "Approvals & Telegram",
  account: "Account",
  ai: "AI model",
  data: "Your data",
};

function matches(query: string, ...texts: string[]): boolean {
  const hay = texts.join(" ").toLowerCase();
  return query
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .every((word) => hay.includes(word));
}

interface SettingsSearchProps {
  query: string;
  onQueryChange: (query: string) => void;
  /** null while the switches load. */
  capabilities: CapabilityStatus[] | null;
  editable: boolean;
  isOwner: boolean;
  busyKey: string | null;
  onToggle: (key: string, enabled: boolean) => void;
  onOpen: (target: SettingsTarget) => void;
}

export function SettingsSearchBox({ query, onQueryChange }: Pick<SettingsSearchProps, "query" | "onQueryChange">) {
  return (
    <div className="relative">
      <Search
        className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
        style={{ color: "var(--text-muted)" }}
        aria-hidden
      />
      <input
        type="search"
        value={query}
        onChange={(e) => onQueryChange(e.target.value)}
        onKeyDown={(e) => e.key === "Escape" && onQueryChange("")}
        placeholder="Search settings: Telegram, password, autopilot, browser…"
        aria-label="Search settings"
        className="w-full rounded-[10px] pl-9 pr-9 py-2.5 text-sm"
        style={{
          backgroundColor: "var(--claw-surface)",
          border: "1px solid var(--claw-border)",
          color: "var(--text-primary)",
        }}
      />
      {query && (
        <button
          type="button"
          onClick={() => onQueryChange("")}
          aria-label="Clear search"
          className="absolute right-2 top-1/2 -translate-y-1/2 p-1 rounded-md"
          style={{ color: "var(--text-muted)" }}
        >
          <X className="w-4 h-4" aria-hidden />
        </button>
      )}
    </div>
  );
}

export default function SettingsSearchResults({
  query,
  capabilities,
  editable,
  isOwner,
  busyKey,
  onToggle,
  onOpen,
}: Omit<SettingsSearchProps, "onQueryChange">) {
  const switches = (capabilities ?? []).filter((item) => {
    const category = categoryOfKey(item.key);
    return matches(query, item.label, item.description, summaryOf(item), item.key.replace(/_/g, " "), category.label);
  });
  const sections = SECTIONS.filter((s) => (isOwner || !s.ownerOnly) && matches(query, s.label, s.hint, s.words));
  const count = switches.length + sections.length;
  const rowStyle = { borderColor: "var(--claw-border)" };

  return (
    <section aria-label="Search results" className="rounded-[14px] p-2 sm:p-3" style={{ backgroundColor: "var(--claw-surface)", border: "1px solid var(--claw-border)" }}>
      <p role="status" className="px-2 pt-1 pb-2 text-xs" style={{ color: "var(--text-muted)" }}>
        {count === 0
          ? `No settings match "${query}". Try a word like Telegram, password, browser or autopilot.`
          : `${count} ${count === 1 ? "setting" : "settings"} match "${query}"`}
      </p>
      <ul>
        {sections.map((s) => (
          <li key={s.label} className="border-t" style={rowStyle}>
            <button
              type="button"
              onClick={() => onOpen(s.target)}
              className="w-full flex items-center gap-3 px-2 py-3 text-left rounded-[8px]"
            >
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-semibold" style={{ color: "var(--text-primary)" }}>
                  {s.label}
                </span>
                <span className="block text-xs mt-0.5" style={{ color: "var(--text-secondary)" }}>
                  {s.hint}
                </span>
              </span>
              <span className="text-[11px] whitespace-nowrap" style={{ color: "var(--text-muted)" }}>
                {TAB_NAMES[s.target.tab]}
              </span>
              <ChevronRight className="w-4 h-4 shrink-0" style={{ color: "var(--text-muted)" }} aria-hidden />
            </button>
          </li>
        ))}
        {switches.map((item) => {
          const category = categoryOfKey(item.key);
          return (
            <li key={item.key} className="border-t flex items-center gap-3 px-2" style={rowStyle}>
              <button
                type="button"
                onClick={() => onOpen({ tab: "permissions", category: category.id, capability: item.key })}
                className="min-w-0 flex-1 flex items-center gap-3 py-3 text-left"
              >
                <span className="min-w-0 flex-1">
                  <span className="block text-sm font-semibold" style={{ color: "var(--text-primary)" }}>
                    {item.label}
                  </span>
                  <span className="block text-xs mt-0.5" style={{ color: "var(--text-secondary)" }}>
                    {summaryOf(item)}
                  </span>
                </span>
                <span className="text-[11px] whitespace-nowrap" style={{ color: "var(--text-muted)" }}>
                  {category.label}
                </span>
              </button>
              <Switch
                checked={item.enabled}
                onChange={(next) => onToggle(item.key, next)}
                busy={busyKey === item.key}
                disabled={!editable}
                aria-label={`${item.label}: ${item.enabled ? "on" : "off"}`}
              />
            </li>
          );
        })}
      </ul>
    </section>
  );
}
