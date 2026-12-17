import { useEffect, useMemo, useState } from "react";

import { api } from "../api/client";
import { Icon } from "../components/Icon";
import { BilibiliSourcePicker } from "../components/BilibiliSourcePicker";
import { WebSourcePreview, isBilibiliVideoInput } from "../components/WebSourcePreview";
import type {
  AppSettings,
  GatewayModel,
  ModelConfig,
  ProcessingProfile,
} from "../types";
import { taskFormDefaults, type OutputMode, type TaskFormDefaults } from "../utils/taskDefaults";
import { selectedBilibiliInputs, type BilibiliSelection } from "../utils/bilibili";

interface Props {
  profiles: ProcessingProfile[];
  gatewayModels: GatewayModel[];
  models: ModelConfig[];
  onCreated: () => Promise<void>;
  editTaskId?: number;
}

function SubtitleCleanup({ checked, onChange }: { checked: boolean; onChange: (value: boolean) => void }) {
  return <div className="subtitle-cleanup">
    <label className="check">
      <input type="checkbox" checked={checked} onChange={event => onChange(event.target.checked)} />
      导出时清洗字幕，另存 TXT
    </label>
    <small>保留带时间轴的字幕。清洗稿会去掉时间戳、合并断句，并处理相邻重复内容。</small>
  </div>;
}

export function NewTaskPage({
  profiles,
  gatewayModels,
  models,
  onCreated,
  editTaskId,
}: Props) {
  const [sourceType, setSourceType] = useState<"URL" | "LOCAL_FILE" | "UPLOAD">("URL");
  const [textSource, setTextSource] = useState<"ASR" | "SUBTITLE">("ASR");
  const [outputMode, setOutputMode] = useState<OutputMode>("DOCUMENT");
  const [audioFormat, setAudioFormat] = useState<TaskFormDefaults["audioFormat"]>("mp3");
  const [subtitleFormat, setSubtitleFormat] = useState<TaskFormDefaults["subtitleFormat"]>("srt");
  const [copySubtitles, setCopySubtitles] = useState(false);
  const [cleanSubtitles, setCleanSubtitles] = useState(false);
  const [subtitleLanguage, setSubtitleLanguage] = useState<TaskFormDefaults["subtitleLanguage"]>("auto");
  const [subtitlePolicy, setSubtitlePolicy] = useState<TaskFormDefaults["subtitlePolicy"]>("prefer_manual");
  const [videoQuality, setVideoQuality] = useState<number | null>(null);
  const [exact, setExact] = useState<{id: string; source: string; input: string} | null>(null);
  const [rateLimit, setRateLimit] = useState(0);
  const [includeCover, setIncludeCover] = useState(false);
  const [includeDanmaku, setIncludeDanmaku] = useState(false);
  const [danmakuFormat, setDanmakuFormat] = useState<"xml" | "ass">("xml");
  const [companionLanguages, setCompanionLanguages] = useState<string[]>([]);
  const [readingWeb, setReadingWeb] = useState(false);
  const urlOnly = ["VIDEO", "SUBTITLE", "COVER", "DANMAKU"].includes(outputMode);
  const isDocument = outputMode === "DOCUMENT";
  const downloadsSubtitles = outputMode === "SUBTITLE" || (outputMode === "VIDEO" && companionLanguages.length > 0);
  const exportsSubtitles = downloadsSubtitles || (isDocument && copySubtitles);
  const [sources, setSources] = useState("");
  const [bilibiliSelection, setBilibiliSelection] = useState<BilibiliSelection | null>(null);
  const [parsingVideo, setParsingVideo] = useState(false);
  const [uploadFiles, setUploadFiles] = useState<File[]>([]);
  const [uploadKey, setUploadKey] = useState(0);
  const [title, setTitle] = useState("");
  const [profileId, setProfileId] = useState("");
  const [asrGatewayId, setAsrGatewayId] = useState("");
  const [asrGatewayModelId, setAsrGatewayModelId] = useState("");
  const [ocrEnabled, setOcrEnabled] = useState(false);
  const [embeddedCaptionFallback, setEmbeddedCaptionFallback] = useState(true);
  const [ocrGatewayId, setOcrGatewayId] = useState("");
  const [ocrGatewayModelId, setOcrGatewayModelId] = useState("");
  const [textEditEnabled, setTextEditEnabled] = useState(false);
  const [textModelId, setTextModelId] = useState("");
  const [exportDirectory, setExportDirectory] = useState("");
  const [exportLayout, setExportLayout] = useState<Pick<AppSettings, "default_export_root" | "export_folders"> | null>(null);
  const [frameStrategy, setFrameStrategy] = useState<
    "fixed_interval" | "scene_change" | "hybrid"
  >("hybrid");
  const [frameInterval, setFrameInterval] = useState(15);
  const [sceneThreshold, setSceneThreshold] = useState(0.35);
  const [maxCandidateFrames, setMaxCandidateFrames] = useState(240);
  const [fusionWindow, setFusionWindow] = useState(8);
  const [busy, setBusy] = useState(false);
  const [picking, setPicking] = useState(false);
  const [pickingOutput, setPickingOutput] = useState(false);
  const [initializing, setInitializing] = useState(true);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => setBilibiliSelection(null), [sources, sourceType, editTaskId]);
  const selectedParts = sourceType === "URL" && !editTaskId && bilibiliSelection?.source === sources
    ? bilibiliSelection : null;
  const singleSource = sources.trim() && !sources.trim().includes("\n") ? sources.trim() : "";
  const inspectionSource = selectedParts
    ? selectedParts.parts.length === 1 ? selectedParts.parts[0].source : "" : singleSource;
  const selectedTrack = outputMode === "VIDEO" && exact?.input === inspectionSource ? exact : null;
  const root = exportDirectory.trim() || exportLayout?.default_export_root;
  const folders = exportLayout?.export_folders;
  const destination = root && folders && [root.replace(/[\\/]+$/, ""), folders[outputMode]].join("\\");
  const companionFolders = outputMode === "VIDEO" && folders ? [
    companionLanguages.length > 0 && folders.SUBTITLE,
    includeCover && folders.COVER,
    includeDanmaku && folders.DANMAKU,
  ].filter(Boolean) : [];

  useEffect(() => {
    let active = true;
    setInitializing(true);
    Promise.all([
      api.settings(),
      editTaskId ? api.task(editTaskId) : Promise.resolve(null),
    ])
      .then(([settings, task]) => {
        if (!active) return;
        const defaults = taskFormDefaults(
          settings,
          task?.snapshot.snapshot_json ?? settings.last_task_config,
          Boolean(task),
        );
        setSourceType(defaults.sourceType);
        setTextSource(defaults.textSource);
        setOutputMode(defaults.outputMode);
        setVideoQuality(defaults.videoQuality);
        setExact(defaults.exactTrack ? {...defaults.exactTrack, input: defaults.sources} : null);
        setRateLimit(defaults.rateLimit);
        setIncludeCover(defaults.includeCover);
        setIncludeDanmaku(defaults.includeDanmaku);
        setDanmakuFormat(defaults.danmakuFormat);
        setCompanionLanguages(defaults.companionLanguages);
        setAudioFormat(defaults.audioFormat);
        setSubtitleFormat(defaults.subtitleFormat);
        setCopySubtitles(defaults.copySubtitles);
        setCleanSubtitles(defaults.cleanSubtitles);
        setSubtitleLanguage(defaults.subtitleLanguage);
        setSubtitlePolicy(defaults.subtitlePolicy);
        setSources(defaults.sources);
        setTitle(defaults.title);
        setProfileId(defaults.profileId);
        setAsrGatewayId(defaults.asrGatewayId);
        setAsrGatewayModelId(defaults.asrGatewayModelId);
        setOcrEnabled(defaults.ocrEnabled);
        setEmbeddedCaptionFallback(defaults.embeddedCaptionFallback);
        setOcrGatewayId(defaults.ocrGatewayId);
        setOcrGatewayModelId(defaults.ocrGatewayModelId);
        setTextEditEnabled(defaults.textEditEnabled);
        setTextModelId(defaults.textModelId);
        setExportLayout({ default_export_root: settings.default_export_root, export_folders: settings.export_folders });
        setExportDirectory(defaults.exportDirectory);
        setFrameStrategy(defaults.frameStrategy);
        setFrameInterval(defaults.frameInterval);
        setSceneThreshold(defaults.sceneThreshold);
        setMaxCandidateFrames(defaults.maxCandidateFrames);
        setFusionWindow(defaults.fusionWindow);
        if (task && task.status !== "QUEUED") {
          setMessage("该任务已经开始处理，只能查看，不能再修改队列配置。");
        } else if (!task && defaults.restored) {
          setMessage("已自动恢复上一个任务的处理方案、模型、OCR、文本整理与导出设置。");
        } else {
          setMessage(null);
        }
      })
      .catch(error => {
        if (active) setMessage(error instanceof Error ? error.message : "设置加载失败");
      })
      .finally(() => {
        if (active) setInitializing(false);
      });
    return () => { active = false; };
  }, [editTaskId]);

  const asrGateways = useMemo(
    () => Array.from(new Map(
      gatewayModels
        .filter(item => item.gateway_type === "ASR" && item.enabled)
        .map(item => [item.gateway_id, item.gateway_name]),
    ).entries()),
    [gatewayModels],
  );
  const asrModels = useMemo(
    () => gatewayModels.filter(
      item => item.gateway_type === "ASR"
        && item.enabled
        && String(item.gateway_id) === asrGatewayId,
    ),
    [asrGatewayId, gatewayModels],
  );
  const ocrGateways = useMemo(
    () => Array.from(new Map(
      gatewayModels
        .filter(item => item.gateway_type === "OCR" && item.enabled)
        .map(item => [item.gateway_id, item.gateway_name]),
    ).entries()),
    [gatewayModels],
  );
  const ocrModels = useMemo(
    () => gatewayModels.filter(
      item => item.gateway_type === "OCR"
        && item.enabled
        && String(item.gateway_id) === ocrGatewayId,
    ),
    [gatewayModels, ocrGatewayId],
  );
  const textModels = useMemo(
    () => models.filter(
      item => item.enabled && item.capabilities.includes("TEXT_PROCESSING"),
    ),
    [models],
  );
  const selectedProfile = useMemo(
    () => profiles.find(item => String(item.id) === profileId),
    [profileId, profiles],
  );
  const selectedTextModel = useMemo(
    () => models.find(item => item.id === (
      textModelId ? Number(textModelId) : selectedProfile?.text_model_id
    )),
    [models, selectedProfile, textModelId],
  );
  const ocrRequired = isDocument && (ocrEnabled || (
    textSource === "SUBTITLE" && embeddedCaptionFallback
  ));

  const pickFiles = async () => {
    setPicking(true);
    setMessage(null);
    try {
      const result = await api.selectMedia();
      if (result.paths.length) {
        setSourceType("LOCAL_FILE");
        setSources(result.paths.join("\n"));
      }
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "无法打开文件选择器");
    } finally {
      setPicking(false);
    }
  };

  const pickOutput = async () => {
    setPickingOutput(true);
    setMessage(null);
    try {
      const result = await api.selectOutputDirectory();
      if (result.path) setExportDirectory(result.path);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "无法打开导出目录选择器");
    } finally {
      setPickingOutput(false);
    }
  };

  const submit = async () => {
    const inputs = sources.split(/\r?\n/).map(value => value.trim()).filter(Boolean);
    if (sourceType === "UPLOAD" ? !uploadFiles.length : !inputs.length) {
      setMessage("请至少选择或输入一个视频、音频或媒体 URL。");
      return;
    }
    if (editTaskId && inputs.length !== 1) {
      setMessage("编辑队列任务时只能保留一个输入来源；批量任务请分别编辑。");
      return;
    }
    if (selectedParts && !selectedParts.parts.length) {
      setMessage("请至少选择一个分 P，或返回直接使用链接。");
      return;
    }
    if ((selectedParts?.parts.length ?? inputs.length) > 100) {
      setMessage("每批最多创建 100 个任务，请分批添加。");
      return;
    }
    if (
      sourceType === "LOCAL_FILE"
      && inputs.some(value => !/^(?:[a-z]:[\\/]|\\\\)/i.test(value))
    ) {
      setMessage("本地媒体必须使用 Windows 绝对路径。");
      return;
    }
    if ((urlOnly || isDocument && textSource === "SUBTITLE") && sourceType !== "URL") {
      setMessage("当前任务需要一个网页链接。");
      return;
    }
    if (ocrRequired && !ocrGatewayModelId && !selectedProfile?.ocr_gateway_model_id) {
      setMessage("识别画面文字或内嵌字幕时必须选择 OCR Gateway 模型，或使用已配置 OCR 的处理方案。");
      return;
    }
    if (isDocument && textEditEnabled && !textModelId && !selectedProfile?.text_model_id) {
      setMessage("启用轻度文本整理时必须选择 TEXT_PROCESSING 模型。");
      return;
    }
    if (isDocument && textEditEnabled && !selectedTextModel?.base_url?.trim()) {
      setMessage("启用轻度文本整理前必须在 LLM 页面为所选模型配置 Base URL。");
      return;
    }
    if (
      isDocument && textEditEnabled
      && selectedTextModel?.secret_source !== "NONE"
      && !selectedTextModel?.secret_configured
    ) {
      setMessage("所选 LLM 的密钥尚不可用；请检查环境变量或重新直接填写密钥。");
      return;
    }
    if (exportDirectory && !/^(?:[a-z]:[\\/]|\\\\)/i.test(exportDirectory)) {
      setMessage("导出目录必须填写 Windows 绝对路径。");
      return;
    }
    setBusy(true);
    setMessage(null);
    try {
      const configuration = {
        pipeline_mode: "REAL",
        output_mode: outputMode,
        download_options: { video_quality: selectedTrack ? null : videoQuality, video_format_id: selectedTrack?.id ?? null,
          video_format_source: selectedTrack?.source ?? null, rate_limit_kib: rateLimit,
          include_cover: includeCover, include_danmaku: includeDanmaku, danmaku_format: danmakuFormat,
          subtitle_languages: companionLanguages, audio_format: audioFormat, subtitle_format: subtitleFormat,
          clean_subtitles: exportsSubtitles && cleanSubtitles,
          subtitle_language: subtitleLanguage, subtitle_policy: subtitlePolicy },
        profile_id: isDocument && profileId ? Number(profileId) : null,
        asr_gateway_model_id: isDocument && asrGatewayModelId
          ? Number(asrGatewayModelId)
          : null,
        ocr_gateway_model_id: isDocument && ocrGatewayModelId
          ? Number(ocrGatewayModelId)
          : null,
        text_model_id: isDocument && textModelId ? Number(textModelId) : null,
        export_directory: exportDirectory === exportLayout?.default_export_root ? null : exportDirectory || null,
        config_overrides: {
          ...(isDocument && { export_copy_subtitles: copySubtitles }),
          ocr_enabled: isDocument && ocrEnabled,
          embedded_subtitle_ocr_fallback: isDocument && textSource === "SUBTITLE" && embeddedCaptionFallback,
          embedded_subtitle_interval_seconds: 1,
          text_edit_enabled: isDocument && textEditEnabled,
          frame_sampling_strategy: frameStrategy,
          ocr_frame_interval_seconds: frameInterval,
          scene_change_threshold: sceneThreshold,
          max_candidate_frames: maxCandidateFrames,
          fusion_window_seconds: fusionWindow,
          keep_timestamps: false,
        },
      };
      const effectiveTextSource = outputMode === "SUBTITLE" ? "SUBTITLE" : isDocument ? textSource : "ASR";
      const taskInputs = selectedParts ? selectedBilibiliInputs(selectedParts, effectiveTextSource) : inputs.map(source => ({
        source,
        source_type: sourceType,
        text_source: effectiveTextSource,
        ...(editTaskId || !isDocument && inputs.length === 1 && title.trim() ? { title: title.trim() || null } : {}),
      }));
      if (editTaskId) {
        await api.updateTask(editTaskId, { ...configuration, input: taskInputs[0] });
        setMessage("队列任务设置已更新。");
      } else {
        const tasks = sourceType === "UPLOAD"
          ? await api.uploadAudio(uploadFiles, configuration)
          : await api.createTasks({ ...configuration, inputs: taskInputs });
        setUploadFiles([]); setUploadKey(value => value + 1);
        setSources(""); setTitle(""); setExact(null);
        setMessage(`已创建 ${tasks.length} 个${isDocument ? "文档转换" : "独立下载"}任务。`);
      }
      await onCreated();
      if (editTaskId) window.location.hash = "/queue";
    } catch (error) {
      setMessage(error instanceof Error ? error.message : (editTaskId ? "保存失败" : "创建失败"));
    } finally {
      setBusy(false);
    }
  };

  return <>
    <header className="page-header">
      <div>
        <h1>{editTaskId ? "编辑队列任务" : "新建任务"}</h1>
        <p>{editTaskId
          ? "保存后会更新输入来源和完整配置快照；任务一旦开始处理就不再允许修改。"
          : "自动沿用上一个任务的处理设置；只需填写新的输入来源即可加入队列。"}</p>
      </div>
    </header>
    <section className="panel form-panel new-task-form" aria-busy={initializing}>
      <fieldset className="purpose-selector" disabled={busy || initializing}>
        <legend>任务用途</legend>
        <div className="segmented">
          {([["DOCUMENT", "生成文档"], ["VIDEO", "仅下载视频"], ["AUDIO", "仅下载 / 提取音频"], ["SUBTITLE", "仅下载字幕"], ["DANMAKU", "仅下载弹幕"], ["COVER", "仅下载封面"]] as const).map(([mode, label]) =>
            <button key={mode} className={outputMode === mode ? "selected" : ""} aria-pressed={outputMode === mode}
              onClick={() => { setOutputMode(mode); if (["VIDEO", "SUBTITLE", "DANMAKU", "COVER"].includes(mode)) { if (sourceType !== "URL") setSources(""); setSourceType("URL"); } }}>
              {label}
            </button>)}
        </div>
      </fieldset>
      <div className="task-columns"><section className="task-pane source-pane"><h2>内容来源</h2>
      {(editTaskId || !isDocument && singleSource && !selectedParts) && <label>任务标题
        <input
          maxLength={300}
          value={title}
          onChange={event => setTitle(event.target.value)}
          placeholder="留空时根据输入来源自动生成"
        />
      </label>}
      <div className="segmented" aria-disabled={busy}>
        <button
          disabled={busy} className={sourceType === "URL" ? "selected" : ""}
          onClick={() => { if (sourceType !== "URL") setSources(""); setSourceType("URL"); }}
        >
          视频网页 URL
        </button>
        <button
          disabled={busy || urlOnly} className={sourceType === "LOCAL_FILE" ? "selected" : ""}
          onClick={() => {
            setSourceType("LOCAL_FILE");
            setTextSource("ASR");
            setSources("");
          }}
        >
          本地视频 / 音频路径
        </button>
        {!editTaskId && <button disabled={busy || urlOnly} className={sourceType === "UPLOAD" ? "selected" : ""}
          onClick={() => { setSourceType("UPLOAD"); setTextSource("ASR"); setOcrEnabled(false); setSources(""); }}>
          上传本地音频
        </button>}
      </div>
      {sourceType === "LOCAL_FILE" && <button onClick={() => void pickFiles()} disabled={picking}>
        {picking ? "等待选择…" : "选择本地媒体文件…"}
      </button>}
      {sourceType !== "UPLOAD" && <label>
        {sourceType === "URL" ? "网页链接或分享文本（每行一个，也可填 B 站 BV / AV 号）" : "本地媒体绝对路径（每行一个）"}
        <textarea
          rows={5}
          disabled={busy || initializing}
          value={sources}
          onChange={event => setSources(event.target.value)}
          placeholder={sourceType === "URL"
            ? "https://www.youtube.com/watch?v=...\nBV1xx411c7mD\nhttps://www.bilibili.com/video/BV1xx411c7mD?p=2"
            : "D:\\Media\\lecture.mp4\nD:\\Media\\audio.m4a"}
        />
      </label>}
      {sourceType === "URL" && navigator.clipboard?.readText && <div className="actions">
        <button disabled={busy || initializing} onClick={async () => {
          try {
            const value = (await navigator.clipboard.readText()).trim();
            if (value) setSources(previous => previous.trim() ? previous.trimEnd() + "\n" + value : value);
          } catch { setMessage("无法读取剪贴板，请在输入框中按 Ctrl+V 粘贴。"); }
        }}>从剪贴板添加链接</button>
      </div>}
      {sourceType === "URL" && !editTaskId && isBilibiliVideoInput(singleSource) && <BilibiliSourcePicker
        key={`parts:${sources}`} source={sources} disabled={busy || initializing}
        onSelect={setBilibiliSelection} onLoading={setParsingVideo}
      />}
      {sourceType === "URL" && inspectionSource && (outputMode === "VIDEO" || !isBilibiliVideoInput(singleSource)) && <WebSourcePreview
        key={`web:${inspectionSource}`} source={inspectionSource} video={outputMode === "VIDEO"} disabled={busy || initializing || parsingVideo}
        allowImport={!editTaskId} exactId={selectedTrack?.id ?? ""} onLoading={setReadingWeb}
        onImport={urls => {setExact(null); setSources(urls);}}
        onTrack={(id, source) => setExact(id ? {id, source, input: inspectionSource} : null)}
      />}
      {sourceType === "UPLOAD" && <label className="audio-upload">选择音频文件
        <input key={uploadKey} type="file" multiple disabled={busy}
          accept=".wav,.mp3,.m4a,.aac,.flac,.ogg,.opus,.wma,.aiff,.aif,.amr"
          onChange={event => {
            const files = Array.from(event.target.files ?? []);
            if (files.length > 20 || files.some(file => file.size > 2 * 1024 ** 3 || file.size === 0)) {
              setMessage("每次最多上传 20 个音频文件，单个文件需大于 0 且不超过 2 GiB。");
              setUploadFiles([]); event.target.value = ""; return;
            }
            setUploadFiles(files); setMessage(null);
          }} />
        <small>支持 WAV、MP3、M4A、FLAC 等格式。上传后会保留任务副本。</small>
        {uploadFiles.map((file, index) => <span key={index}>{file.name} · {(file.size / 1024 ** 2).toFixed(2)} MB</span>)}
      </label>}
      </section><section className="task-pane settings-pane"><h2>{isDocument ? "文档处理" : "下载选项"}</h2>
      {outputMode === "VIDEO" && <>
        <label>视频画质
          <select value={selectedTrack ? "exact" : videoQuality ?? ""} onChange={e => {
            setExact(null); setVideoQuality(e.target.value ? Number(e.target.value) : null);
          }}>
            {selectedTrack && <option value="exact">指定网页轨道 · {selectedTrack.id}</option>}
            <option value="">自动 · 最佳可用画质</option>
            {[4320,2160,1440,1080,720,540,480,360,240,144].map(n => <option key={n} value={n}>
              {n}p{n === 2160 ? "（4K）" : n === 4320 ? "（8K）" : ""} 及以下
            </option>)}
          </select><small>按画面短边选档，适用于横屏和竖屏。批量下载时，每条视频独立选择。</small>
        </label>
        <fieldset className="companion-options"><legend>随视频保存</legend>
          <label className="check"><input type="checkbox" checked={includeCover} onChange={e => setIncludeCover(e.target.checked)}/>视频封面</label>
          <label className="check"><input type="checkbox" checked={includeDanmaku} onChange={e => setIncludeDanmaku(e.target.checked)}/>弹幕（支持的网页）</label>
          {[["zh","中文字幕"],["en","英文字幕"],["ja","日文字幕"]].map(([lang,label]) =>
            <label className="check" key={lang}><input type="checkbox" checked={companionLanguages.includes(lang)} onChange={e =>
              setCompanionLanguages(e.target.checked ? [...companionLanguages, lang] : companionLanguages.filter(l => l !== lang))}/>{label}</label>)}
        </fieldset>
      </>}
      {(outputMode === "VIDEO" && includeDanmaku || outputMode === "DANMAKU") && <label>弹幕格式
        <select value={danmakuFormat} onChange={e => setDanmakuFormat(e.target.value as "xml" | "ass")}>
          <option value="xml">XML · 保留原始弹幕</option><option value="ass">ASS · 播放器叠加显示</option>
        </select><small>支持提供 XML 弹幕的网页，如 B 站视频分 P。</small>
      </label>}
      {outputMode === "COVER" && <p>保存网页提供的封面原图。</p>}
      {(outputMode === "VIDEO" || outputMode === "AUDIO") && sourceType === "URL" && <label>媒体下载限速（KiB/s）
        <input type="number" min="0" max="1048576" step="1" value={rateLimit} onChange={e =>
          setRateLimit(Math.min(1048576, Math.max(0, Math.floor(Number(e.target.value) || 0))))}/><small>0 表示不限速。</small>
      </label>}
      {outputMode === "AUDIO" && <label>音频格式
        <select value={audioFormat} onChange={event => setAudioFormat(event.target.value as typeof audioFormat)}>
          <option value="mp3">MP3</option><option value="m4a">M4A（AAC）</option><option value="wav">WAV（PCM）</option><option value="original">原始音轨（MKA，无需重新编码）</option>
        </select>
        <small>WAV 保留原采样率和声道，文件较大。MP3 和 M4A 的采样率与声道数受编码器限制。</small>
      </label>}
      {(downloadsSubtitles || (isDocument && textSource === "SUBTITLE")) && <fieldset>
        <legend>{isDocument ? "平台字幕偏好" : "导出字幕"}</legend>
        <div className="form-grid">
          {outputMode !== "VIDEO" && <label>字幕语言<select value={subtitleLanguage} onChange={event => setSubtitleLanguage(event.target.value as typeof subtitleLanguage)}>
            <option value="auto">中文优先，其次英文</option><option value="zh">仅中文</option><option value="en">仅英文</option><option value="ja">仅日文</option>
          </select></label>}
          <label>字幕来源<select value={subtitlePolicy} onChange={event => setSubtitlePolicy(event.target.value as typeof subtitlePolicy)}>
            <option value="prefer_manual">优先人工，回退自动</option><option value="manual_only">仅人工字幕</option><option value="automatic_only">仅自动字幕</option>
          </select></label>
          {!isDocument && <label>字幕格式<select value={subtitleFormat} onChange={event => setSubtitleFormat(event.target.value as typeof subtitleFormat)}>
            <option value="srt">SRT</option><option value="vtt">WebVTT</option>
          </select></label>}
        </div>
        {downloadsSubtitles && <SubtitleCleanup checked={cleanSubtitles} onChange={setCleanSubtitles} />}
        {outputMode === "SUBTITLE" && <small>仅获取平台提供的字幕。部分字幕需先登录网站。</small>}
      </fieldset>}
      {isDocument && <>
      <fieldset>
        <legend>文本获取方式</legend>
        <div className="segmented">
          <button
            className={textSource === "ASR" ? "selected" : ""}
            onClick={() => setTextSource("ASR")}
          >
            ASR 语音识别
          </button>
          <button
            className={textSource === "SUBTITLE" ? "selected" : ""}
            onClick={() => {
              setTextSource("SUBTITLE");
              if (sourceType !== "URL") {
                setSourceType("URL");
                setSources("");
              }
            }}
          >
            优先抓取字幕（缺失时 ASR）
          </button>
        </div>
        {textSource === "SUBTITLE" && <div className="notice">
          B 站优先读取当前分 P 的播放器字幕，再尝试 yt-dlp；按上方语言与来源偏好选择字幕。
          启用下方选项后会继续 OCR 视频下方的硬字幕；仍未发现字幕时，自动调用当前处理方案中的 ASR 模型识别音频。
        </div>}
        {textSource === "SUBTITLE" && <label className="check">
          <input type="checkbox" checked={embeddedCaptionFallback} onChange={event => setEmbeddedCaptionFallback(event.target.checked)} />
          没有平台字幕时识别视频下方内嵌字幕（需要 OCR 模型）
        </label>}
      </fieldset>
      <div className="form-grid">
        <label>处理方案
          <select
            value={profileId}
            onChange={event => {
              const value = event.target.value;
              setProfileId(value);
              const profile = profiles.find(item => String(item.id) === value);
              if (profile) {
                setOcrEnabled(profile.ocr_enabled);
                setTextEditEnabled(Boolean(profile.text_model_id));
              }
            }}
          >
            <option value="">默认 / 上次使用</option>
            {profiles.filter(item => item.enabled).map(item => (
              <option key={item.id} value={item.id}>{item.name}</option>
            ))}
          </select>
        </label>
        <label>{textSource === "SUBTITLE" ? "ASR 回退 Gateway" : "ASR Gateway"}
          <select
            value={asrGatewayId}
            onChange={event => {
              setAsrGatewayId(event.target.value);
              setAsrGatewayModelId("");
            }}
          >
            <option value="">使用处理方案中的 Gateway</option>
            {asrGateways.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select>
        </label>
        <label>{textSource === "SUBTITLE" ? "ASR 回退模型" : "ASR 模型"}
          <select
            value={asrGatewayModelId}
            disabled={!asrGatewayId}
            onChange={event => setAsrGatewayModelId(event.target.value)}
          >
            <option value="">使用处理方案中的模型</option>
            {asrModels.map(item => (
              <option key={item.id} value={item.id}>{item.display_name}</option>
            ))}
          </select>
        </label>
      </div>
      {selectedProfile && <div className="notice">
        <strong>当前方案模型：</strong>{" "}
        ASR {selectedProfile.asr_selection?.display_name ?? "未设置"}；
        OCR {selectedProfile.ocr_enabled
          ? selectedProfile.ocr_selection?.display_name ?? "未设置"
          : "关闭"}；
        文本整理 {selectedProfile.text_selection?.display_name ?? "未启用"}。
      </div>}

      <label className="check">
        <input
          type="checkbox"
          checked={ocrEnabled}
          onChange={event => setOcrEnabled(event.target.checked)}
        />
        启用真实视频抽帧、OCR 与 ASR/OCR 时间线融合
      </label>
      {ocrRequired && <>
        <div className="form-grid">
          <label>OCR Gateway
            <select
              value={ocrGatewayId}
              onChange={event => {
                setOcrGatewayId(event.target.value);
                setOcrGatewayModelId("");
              }}
            >
              <option value="">使用处理方案中的 Gateway</option>
              {ocrGateways.map(([id, name]) => (
                <option key={id} value={id}>{name}</option>
              ))}
            </select>
          </label>
          <label>OCR 模型
            <select
              value={ocrGatewayModelId}
              disabled={!ocrGatewayId}
              onChange={event => setOcrGatewayModelId(event.target.value)}
            >
              <option value="">使用处理方案中的模型</option>
              {ocrModels.map(item => (
                <option key={item.id} value={item.id}>{item.display_name}</option>
              ))}
            </select>
          </label>
        </div>
        {ocrEnabled && <details>
          <summary>OCR 抽帧与融合参数</summary>
          <div className="form-grid">
            <label>抽帧策略
              <select
                value={frameStrategy}
                onChange={event => setFrameStrategy(event.target.value as typeof frameStrategy)}
              >
                <option value="hybrid">固定间隔 + 画面变化</option>
                <option value="fixed_interval">固定间隔</option>
                <option value="scene_change">画面变化</option>
              </select>
            </label>
            <label>固定间隔（秒）
              <input
                type="number"
                min={1}
                max={3600}
                value={frameInterval}
                onChange={event => setFrameInterval(Number(event.target.value))}
              />
            </label>
            <label>场景阈值
              <input
                type="number"
                min={0}
                max={1}
                step={0.01}
                value={sceneThreshold}
                onChange={event => setSceneThreshold(Number(event.target.value))}
              />
            </label>
            <label>最大候选帧
              <input
                type="number"
                min={1}
                max={10000}
                value={maxCandidateFrames}
                onChange={event => setMaxCandidateFrames(Number(event.target.value))}
              />
            </label>
            <label>ASR 关联窗口（秒）
              <input
                type="number"
                min={0}
                max={300}
                value={fusionWindow}
                onChange={event => setFusionWindow(Number(event.target.value))}
              />
            </label>
          </div>
        </details>}
      </>}

      <label className="check">
        <input
          type="checkbox"
          checked={textEditEnabled}
          onChange={event => setTextEditEnabled(event.target.checked)}
        />
        启用 LLM 忠实轻度整理（响应不合规则自动回退原文）
      </label>
      {textEditEnabled && <label>文本模型
        <select value={textModelId} onChange={event => setTextModelId(event.target.value)}>
          <option value="">使用处理方案中的模型</option>
          {textModels.map(item => <option key={item.id} value={item.id}>{item.display_name || item.name}</option>)}
        </select>
      </label>}
      <fieldset>
        <legend>导出字幕</legend>
        <label className="check">
          <input type="checkbox" checked={copySubtitles} onChange={event => setCopySubtitles(event.target.checked)} />
          随文档导出 SRT 字幕
        </label>
        {copySubtitles && <SubtitleCleanup checked={cleanSubtitles} onChange={setCleanSubtitles} />}
        <small>有时间轴时，字幕保存在文档的配套数据目录中。</small>
      </fieldset>
      </>}

      </section></div>
      <fieldset>
        <legend>任务导出位置</legend>
        <div className="form-grid">
          <label>导出根目录（绝对路径）
            <input
              value={exportDirectory}
              onChange={event => setExportDirectory(event.target.value)}
              placeholder={exportLayout?.default_export_root || "使用默认导出目录"}
            />
          </label>
          <button onClick={() => void pickOutput()} disabled={pickingOutput}>
            {pickingOutput ? "等待选择…" : "选择导出文件夹…"}
          </button>
        </div>
        {destination && <div className="break">保存到 <strong>{destination}</strong></div>}
        {companionFolders.length > 0 && <small>随附文件分别保存到同级的{companionFolders.join("、")}文件夹。</small>}
        <small>{isDocument ? "Markdown、Word、配图和追溯资料保存在一起。" : "同名文件自动增加序号，任务工作区保留成品副本。"}</small>
      </fieldset>

      {isDocument && <div className="notice">
        不启用文本模型时，转写后会等待人工校对。可将初稿交给网页大模型修改后填回，也可直接使用初稿完成。
        LLM、OCR、ASR 连接分别在左侧对应页面配置。
      </div>}
      {message && <p className="form-message">{message}</p>}
      <div className="actions">
        <button className="primary" disabled={busy || initializing || parsingVideo || readingWeb} onClick={() => void submit()}>
          <Icon name="plus" width="17" height="17" />
          {busy ? (editTaskId ? "正在保存…" : (sourceType === "UPLOAD" ? "正在上传音频…" : "正在创建…")) : (editTaskId ? "保存队列修改" : "加入处理队列")}
        </button>
        {selectedParts && <span className="bilibili-selection-count" role="status">
          将创建 {selectedParts.parts.length} 个分 P {isDocument ? "转换" : "下载"}任务
        </span>}
        <button disabled={busy || (!sources && !uploadFiles.length)} onClick={() => { setSources(""); setUploadFiles([]); setUploadKey(value => value + 1); }}>清空输入</button>
        {editTaskId && <button onClick={() => { window.location.hash = "/queue"; }}>取消编辑</button>}
      </div>
    </section>
  </>;
}
