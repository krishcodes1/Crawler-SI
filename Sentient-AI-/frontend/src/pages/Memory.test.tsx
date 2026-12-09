/**
 * Tests for the Memory page's origin tag: each memory says where its words came from, "You",
 * "Assistant", "After reading tips.example.org" or "System".
 *
 * Why it exists: a memory goes into every future conversation, so the owner must be able to tell
 * one they wrote from one the assistant proposed after reading a web page or an email.
 */

import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Memory, User } from "@/types";

vi.mock("@/services/api", () => ({
  createMemory: vi.fn(),
  deleteMemory: vi.fn(),
  getMe: vi.fn(),
  getMemories: vi.fn(),
  updateMemory: vi.fn(),
  updateSettings: vi.fn(),
}));

import MemoryPage from "@/pages/Memory";
import * as api from "@/services/api";

const mocked = vi.mocked(api);

const ME: User = {
  id: "u1",
  email: "me@example.com",
  name: "Me",
  created_at: "2026-12-01T00:00:00Z",
  default_permission_tier: "user_confirm",
  rate_limit: 60,
  memory_enabled: true,
};

function memory(id: string, content: string, origin: Memory["origin"], detail: string | null = null): Memory {
  return {
    id,
    content,
    category: "fact",
    source: origin === "owner" ? "user" : "agent",
    origin,
    origin_detail: detail,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
  };
}

describe("Memory page", () => {
  it("tags each memory with where its words came from", async () => {
    mocked.getMe.mockResolvedValue(ME);
    mocked.getMemories.mockResolvedValue([
      memory("m1", "Likes tea", "owner"),
      memory("m2", "Prefers meetings after 11am", "agent"),
      memory("m3", "Prefers French", "untrusted", "tips.example.org"),
      memory("m4", "Uses Crawler on a Mac", "system"),
    ]);
    render(<MemoryPage />);

    await screen.findByText("Likes tea");
    expect(screen.getByText("You")).toBeInTheDocument();
    expect(screen.getByText("Assistant")).toBeInTheDocument();
    expect(screen.getByText("After reading tips.example.org")).toBeInTheDocument();
    expect(screen.getByText("System")).toBeInTheDocument();
  });
});
