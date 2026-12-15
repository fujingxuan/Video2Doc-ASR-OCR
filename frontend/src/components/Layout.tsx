import { useEffect, useState, type ReactNode } from "react";
import packageInfo from "../../package.json";
import { api } from "../api/client";
import { Icon, type IconName } from "./Icon";

const groups: { label: string; links: { target: string; label: string; icon: IconName }[] }[] = [
  { label: "工作空间", links: [
    { target: "/", label: "任务总览", icon: "overview" },
    { target: "/new", label: "新建任务", icon: "plus" },
    { target: "/queue", label: "任务队列", icon: "queue" },
    { target: "/trash", label: "回收站", icon: "trash" },
  ] },
  { label: "模型与处理", links: [
    { target: "/asr", label: "ASR 语音识别", icon: "audio" },
    { target: "/ocr", label: "OCR 画面识别", icon: "scan" },
    { target: "/llm", label: "LLM 文本整理", icon: "text" },
    { target: "/profiles", label: "处理方案", icon: "layers" },
  ] },
];

function SubtitleCleanerButton() {
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState("");
  const [launched, setLaunched] = useState(false);
  useEffect(() => {
    if (!launched) return;
    const timer = window.setTimeout(() => setLaunched(false), 2800);
    return () => window.clearTimeout(timer);
  }, [launched]);

  async function open() {
    setError("");
    setOpening(true);
    try {
      await api.openSubtitleCleaner();
      setLaunched(true);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "无法启动字幕清洗工具。");
    } finally {
      setOpening(false);
    }
  }
  return (
    <>
      <button type="button" onClick={open} disabled={opening || launched}
        title="在独立窗口清洗本地 TXT、SRT、VTT，保留原件" aria-label="字幕清洗">
        <Icon name={launched ? "check" : "edit"} />
        <span aria-live="polite">{opening ? "正在打开…" : launched ? "已启动字幕清洗" : "字幕清洗"}</span>
      </button>
      {error && <small className="cleaner-error" role="alert">{error}</small>}
    </>
  );
}

export function Layout({ path, children }: { path: string; children: ReactNode }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const navigate = (target: string) => {
    setMenuOpen(false);
    window.location.hash = target;
  };
  const current = groups.flatMap(group => group.links).find(link => link.target === path)?.label ?? "应用设置";
  return (
    <div className="shell">
      <aside className={menuOpen ? "sidebar menu-open" : "sidebar"}>
        <a className="brand" href="#/" aria-label="Video2Doc 任务总览">
          <span className="brand-mark"><Icon name="play" width="27" height="27" /></span>
          <span><strong>Video2Doc<span className="brand-dot">.</span></strong></span>
        </a>
        <button className="mobile-menu" aria-expanded={menuOpen} aria-controls="workspace-navigation" onClick={() => setMenuOpen(!menuOpen)}>{menuOpen ? "收起导航" : "导航"}</button>
        <nav id="workspace-navigation" aria-label="主导航">
          {groups.map(group => <div className="nav-group" key={group.label}>
            <p className="nav-label">{group.label}</p>
            {group.links.map(({ target, label, icon }) => <button key={target} aria-current={path === target ? "page" : undefined} className={path === target ? "active" : ""} onClick={() => navigate(target)}><Icon name={icon} /><span>{label}</span>{path === target && <span className="nav-dot" />}</button>)}
          </div>)}
          <div className="nav-group">
            <p className="nav-label">本地工具</p>
            <SubtitleCleanerButton />
          </div>
        </nav>
        <div className="sidebar-footer">
          <button className={`settings-nav ${path === "/settings" ? "active" : ""}`} aria-current={path === "/settings" ? "page" : undefined} onClick={() => navigate("/settings")}><Icon name="settings" /><span>应用设置</span><small>v{packageInfo.version}</small></button>
        </div>
      </aside>
      <div className="workspace">
        <div className="workspace-bar"><div className="breadcrumb">工作空间<span>/</span><strong>{current}</strong></div><div className="workspace-actions"><span className="local-label"><span />本地工作台</span><button className="primary compact" onClick={() => navigate("/new")}><Icon name="plus" width="16" height="16" />新建任务</button></div></div>
        <main id="main-content" className="main">{children}</main>
      </div>
    </div>
  );
}
