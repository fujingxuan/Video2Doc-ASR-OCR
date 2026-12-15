import type { BilibiliPart, BilibiliPreview } from "../types";

export interface BilibiliSelection {
  source: string;
  parts: BilibiliPart[];
}

export function filterBilibiliParts(parts: BilibiliPart[], query: string): BilibiliPart[] {
  const keyword = query.trim().toLowerCase();
  if (!keyword) return parts;
  if (/^p?\d+$/.test(keyword)) {
    return parts.filter(part => part.page === Number(keyword.replace(/^p/, "")));
  }
  return parts.filter(part => part.title.toLowerCase().includes(keyword));
}

export function initialBilibiliSelection(preview: BilibiliPreview): Set<number> {
  return new Set(preview.parts.filter(part => part.page === preview.selected_page).map(part => part.cid));
}

export function formatPartDuration(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) return "时长未知";
  const rounded = Math.round(seconds);
  const minutes = Math.floor(rounded / 60);
  return `${minutes}:${String(rounded % 60).padStart(2, "0")}`;
}

export function selectedBilibiliInputs(selection: BilibiliSelection, textSource: "ASR" | "SUBTITLE") {
  return selection.parts.map(part => ({
    source: part.source,
    source_type: "URL" as const,
    text_source: textSource,
    title: part.task_title,
    original_source: selection.source,
  }));
}
