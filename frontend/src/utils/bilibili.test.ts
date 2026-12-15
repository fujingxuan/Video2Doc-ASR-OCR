import { describe, expect, it } from "vitest";

import type { BilibiliPreview } from "../types";
import {
  filterBilibiliParts, formatPartDuration, initialBilibiliSelection, selectedBilibiliInputs,
} from "./bilibili";

const preview: BilibiliPreview = {
  title: "课程", bvid: "BV1xx411c7mD", source: "https://www.bilibili.com/video/BV1xx411c7mD?p=2",
  selected_page: 2,
  parts: ["行列式", "矩阵", "矩阵运算"].map((title, index) => ({
    page: index + 1, cid: 101 + index, title, duration: 600,
    source: `https://www.bilibili.com/video/BV1xx411c7mD?p=${index + 1}`,
    task_title: `P${index + 1} ${title} — 课程`,
  })),
};

describe("Bilibili course selection", () => {
  it("initially selects the linked part, without adding the whole course", () => {
    expect([...initialBilibiliSelection(preview)]).toEqual([102]);
    expect([...initialBilibiliSelection({ ...preview, selected_page: 9 })]).toEqual([]);
  });

  it("filters by actual part number or title", () => {
    expect(filterBilibiliParts(preview.parts, "P2").map(part => part.cid)).toEqual([102]);
    expect(filterBilibiliParts(preview.parts, "矩阵").map(part => part.cid)).toEqual([102, 103]);
    expect(filterBilibiliParts(preview.parts, "")).toHaveLength(3);
    expect(filterBilibiliParts(preview.parts, "4")).toHaveLength(0);
  });

  it("sends only selected parts with distinct URLs and source provenance", () => {
    const inputs = selectedBilibiliInputs({ source: preview.source, parts: preview.parts.slice(1) }, "SUBTITLE");
    expect(inputs).toHaveLength(2);
    expect(inputs.map(input => input.source)).toEqual(preview.parts.slice(1).map(part => part.source));
    expect(inputs[0]).toMatchObject({ title: "P2 矩阵 — 课程", text_source: "SUBTITLE", original_source: preview.source });
    expect(selectedBilibiliInputs({ source: preview.source, parts: [] }, "ASR")).toEqual([]);
  });

  it("keeps unknown and zero duration distinct", () => {
    expect(formatPartDuration(null)).toBe("时长未知");
    expect(formatPartDuration(0)).toBe("0:00");
    expect(formatPartDuration(61)).toBe("1:01");
    expect(formatPartDuration(3599.9)).toBe("60:00");
  });
});
