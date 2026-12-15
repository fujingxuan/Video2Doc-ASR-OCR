import { useEffect, useRef, useState } from "react";

import { api } from "../api/client";
import type { BilibiliPreview } from "../types";
import {
  filterBilibiliParts, formatPartDuration, initialBilibiliSelection,
  type BilibiliSelection,
} from "../utils/bilibili";

interface Props {
  source: string;
  disabled: boolean;
  onSelect: (selection: BilibiliSelection | null) => void;
  onLoading: (loading: boolean) => void;
}

export function BilibiliSourcePicker({ source, disabled, onSelect, onLoading }: Props) {
  const [preview, setPreview] = useState<BilibiliPreview | null>(null);
  const [selected, setSelected] = useState(new Set<number>());
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => { request.current?.abort(); onLoading(false); }, [onLoading]);

  const load = async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    onLoading(true);
    setError("");
    try {
      const result = await api.previewBilibili(source, controller.signal);
      if (controller.signal.aborted) return;
      const selection = initialBilibiliSelection(result);
      setPreview(result);
      setSelected(selection);
      setQuery("");
      onSelect({ source, parts: result.parts.filter(part => selection.has(part.cid)) });
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(failure instanceof Error ? failure.message : "视频解析失败，请稍后重试");
      }
    } finally {
      if (!controller.signal.aborted) { setLoading(false); onLoading(false); }
    }
  };

  const select = (next: Set<number>) => {
    setSelected(next);
    onSelect({ source, parts: preview?.parts.filter(part => next.has(part.cid)) ?? [] });
  };
  const visibleParts = filterBilibiliParts(preview?.parts ?? [], query);
  const isSingleInput = source.trim().split(/\r?\n/).filter(Boolean).length === 1;

  return <div className="bilibili-picker" aria-busy={loading}>
    <div className="actions">
      <button disabled={disabled || loading || !isSingleInput} onClick={() => void load()}>
        {loading ? "正在解析视频…" : "解析 B 站视频 / 选择分 P"}
      </button>
      {preview && <button disabled={disabled || loading} onClick={() => {
        setPreview(null); setSelected(new Set()); setError(""); onSelect(null);
      }}>返回直接使用链接</button>}
    </div>
    {error && <p role="alert" className="error-text">{error}</p>}
    {preview && <fieldset disabled={disabled || loading}>
      <legend>{preview.title}</legend>
      <p className="bilibili-selection-count" role="status">
        共 {preview.parts.length} P，已选 {selected.size} P。默认选中链接指向的 P{preview.selected_page}。
      </p>
      <label>筛选分 P
        <input type="search" placeholder="输入分 P 标题或编号" value={query}
          onChange={event => setQuery(event.target.value)} />
      </label>
      <div className="actions">
        <button onClick={() => select(new Set([...selected, ...visibleParts.map(part => part.cid)]))}>
          全选当前结果
        </button>
        <button onClick={() => select(new Set())}>取消全部选择</button>
      </div>
      {selected.size > 100 && <p role="alert" className="error-text">每批最多创建 100 个任务，请减少勾选数量。</p>}
      <div className="bilibili-parts">
        {visibleParts.map(part => <label key={part.cid} className="check bilibili-part">
          <input type="checkbox" checked={selected.has(part.cid)} onChange={event => {
            const next = new Set(selected);
            if (event.target.checked) next.add(part.cid);
            else next.delete(part.cid);
            select(next);
          }} />
          <span className="bilibili-part-title">P{part.page} · {part.title}</span>
          <span className="bilibili-part-duration">{formatPartDuration(part.duration)}</span>
        </label>)}
        {!visibleParts.length && <p>没有匹配的分 P。</p>}
      </div>
    </fieldset>}
  </div>;
}
