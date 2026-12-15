import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import type { WebPreview, WebTrack } from "../types";

export function isBilibiliVideoInput(text: string) {
  if (/^[ab]v[\da-z]+(?:\?p=\d+)?$/i.test(text.trim())) return true;
  const link = text.match(/https?:\/\/[^\s，。！？、【】（）]+/i)?.[0];
  if (!link) return false;
  try {
    const url = new URL(link);
    return /^(www\.)?b23\.tv$/i.test(url.hostname) ||
      /^(?:(?:www|m)\.)?bilibili\.com$/i.test(url.hostname) && /^\/video\/(?:BV|av)/i.test(url.pathname);
  } catch { return false; }
}

function trackLabel(track: WebTrack) {
  return [track.width && track.height ? `${track.width}×${track.height}` : track.note || "分辨率未知",
    track.width && track.height && track.note, track.fps && `${track.fps} fps`, track.dynamic_range, track.codec, track.ext,
    track.bitrate && `${Math.round(track.bitrate)} kb/s`, `#${track.id}`].filter(Boolean).join(" · ");
}

interface Props {
  source: string; video: boolean; disabled: boolean; allowImport: boolean;
  exactId: string; onTrack: (id: string, source: string) => void; onImport: (urls: string) => void;
  onLoading: (value: boolean) => void;
}

export function WebSourcePreview({source, video, disabled, allowImport, exactId, onTrack, onImport, onLoading}: Props) {
  const [preview, setPreview] = useState<WebPreview | null>(null);
  const [start, setStart] = useState(1);
  const [collection, setCollection] = useState(false);
  const [chosen, setChosen] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => {request.current?.abort(); onLoading(false);}, [onLoading]);

  async function inspect(offset: number, expand = collection) {
    request.current?.abort();
    const ctrl = new AbortController();
    request.current = ctrl;
    setLoading(true); onLoading(true); setError("");
    try {
      const result = await api.previewWeb(source, offset, ctrl.signal, expand);
      if (ctrl.signal.aborted) return;
      setPreview(result); setStart(offset); setCollection(expand); setChosen([]);
    } catch (failure) {
      if (!ctrl.signal.aborted) setError(failure instanceof Error ? failure.message : "解析网页失败");
    } finally {
      if (!ctrl.signal.aborted) {setLoading(false); onLoading(false);}
    }
  }

  return <div className="web-preview" aria-busy={loading}>
    <div className="actions"><button disabled={disabled || loading} onClick={() => void inspect(1, false)}>
      {loading ? "正在读取网页…" : video ? "读取网页画质和条目" : "读取网页信息和条目"}
    </button>
      {allowImport && /[?&]list=/.test(source) && <button disabled={disabled || loading} onClick={() => void inspect(1, true)}>读取关联播放列表</button>}
    </div>
    {error && <p role="alert" className="error-text">{error}</p>}
    {preview && <fieldset disabled={disabled || loading}>
      <legend>{preview.platform}</legend><strong>{preview.title}</strong>
      {preview.playlist ? <>
        {allowImport && <>
          <div className="actions"><button onClick={() => setChosen(preview.entries.map(item => item.source))}>选择本页</button>
            <button onClick={() => setChosen([])}>清除选择</button></div>
          <div className="bilibili-parts">{preview.entries.map(item => <label className="check bilibili-part" key={item.source}>
            <input type="checkbox" checked={chosen.includes(item.source)} onChange={e => setChosen(e.target.checked
              ? [...chosen, item.source] : chosen.filter(v => v !== item.source))}/>
            <span>{item.index}. {item.title}</span>
          </label>)}</div>
          <div className="actions">
            {start > 1 && <button onClick={() => void inspect(Math.max(1,start-100))}>上一页</button>}
            {preview.next_start && <button onClick={() => void inspect(preview.next_start!)}>下一页</button>}
            <button disabled={!chosen.length} onClick={() => onImport(preview.entries.filter(i => chosen.includes(i.source)).map(i => i.source).join("\n"))}>
              填入所选链接（{chosen.length}）</button>
          </div>
        </>}
        {!allowImport && <small>编辑单个任务时请填入具体视频的链接。</small>}
        {!preview.entries.length && <small>当前页没有可加入队列的视频链接。</small>}
      </> : video && (preview.tracks.length ? <label>网页实际提供的轨道
        <select value={exactId} onChange={e => onTrack(e.target.value, preview.source)}>
          <option value="">按画质上限自动选择</option>
          {preview.tracks.map(t => <option key={t.id} value={t.id}>{trackLabel(t)}</option>)}
        </select></label> : <small>网页未报告可选轨道，可以使用自动画质。</small>)}
    </fieldset>}
  </div>;
}
