'use client';

import { useEffect, useRef, useState } from "react";
import { UploadCloud, Captions, Languages, Download, Sparkles, Loader2, FileVideo, CheckCircle2 } from "lucide-react";

type WordTiming = { start: number; end: number; text: string };
type Segment = {
  start: number;
  end: number;
  text: string;
  words?: WordTiming[];
  source_words?: WordTiming[];
};
type TurnstileOptions = {
  sitekey: string;
  theme?: "dark" | "light";
  callback: (token: string) => void;
  "expired-callback"?: () => void;
  "error-callback"?: () => void;
};
declare global {
  interface Window {
    turnstile?: {
      render: (container: HTMLElement, options: TurnstileOptions) => string;
      reset: (widgetId?: string) => void;
      remove: (widgetId: string) => void;
    };
  }
}

const MAX_FILE_SIZE = 200 * 1024 * 1024;
const languages = [
  { value: "Hindi", label: "Hindi" },
  { value: "Marathi", label: "Marathi" },
  { value: "Hinglish", label: "Hinglish (Roman Hindi)" },
  { value: "English", label: "English" },
];

function stamp(seconds: number) {
  const ms = Math.max(0, Math.floor(seconds * 1000));
  const h = Math.floor(ms / 3600000);
  const m = Math.floor((ms % 3600000) / 60000);
  const s = Math.floor((ms % 60000) / 1000);
  const milli = ms % 1000;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")},${String(milli).padStart(3, "0")}`;
}


async function readApiJson(response: Response, stage: string): Promise<any> {
  const body = await response.text();
  try {
    return JSON.parse(body);
  } catch {
    const preview = body.slice(0, 160).replace(/\s+/g, " ");
    throw new Error(
      `${stage} returned non-JSON (HTTP ${response.status}): ${preview || "(empty response)"}`
    );
  }
}

export default function Home() {
  const [file, setFile] = useState<File | null>(null);
  const [language, setLanguage] = useState("Hindi");
  const [segments, setSegments] = useState<Segment[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState(false);
  const [siteKey, setSiteKey] = useState("");
  const [captchaToken, setCaptchaToken] = useState("");
  const [captchaStatus, setCaptchaStatus] = useState("Loading security verification...");
  const [captchaRetry, setCaptchaRetry] = useState(0);
  const [progress, setProgress] = useState(0);
  const [progressText, setProgressText] = useState("");
  const [renderBusy, setRenderBusy] = useState(false);
  const [renderStatus, setRenderStatus] = useState("");
  const [renderError, setRenderError] = useState("");
  const captchaRef = useRef<HTMLDivElement>(null);
  const widgetIdRef = useRef<string | null>(null);
  const isVideoFile = Boolean(file && (
    file.type === "video/mp4" ||
    file.type === "video/quicktime" ||
    /\.(mp4|mov)$/i.test(file.name)
  ));

  useEffect(() => {
    fetch("/api/upload", { cache: "no-store" })
      .then(async response => {
        const data = await readApiJson(response, "CAPTCHA setup");
        if (!response.ok) throw new Error(data.error || "CAPTCHA setup is unavailable.");
        setSiteKey(data.siteKey);
      })
      .catch(reason => setError(reason instanceof Error ? reason.message : "Could not load CAPTCHA."));
  }, []);

  useEffect(() => {
    if (!siteKey || !captchaRef.current) return;
    let cancelled = false;
    let timeoutId: ReturnType<typeof setTimeout> | undefined;
    let script: HTMLScriptElement | null = null;

    const showLoadError = () => {
      if (cancelled) return;
      setCaptchaToken("");
      setCaptchaStatus("CAPTCHA could not connect. Check your connection and try again.");
    };

    const renderWidget = () => {
      if (cancelled || !window.turnstile || !captchaRef.current || widgetIdRef.current) return;
      if (timeoutId) clearTimeout(timeoutId);
      try {
        widgetIdRef.current = window.turnstile.render(captchaRef.current, {
          sitekey: siteKey,
          theme: "dark",
          callback: token => {
            setCaptchaToken(token);
            setCaptchaStatus("Verified");
          },
          "expired-callback": () => {
            setCaptchaToken("");
            setCaptchaStatus("CAPTCHA expired. Please verify again.");
          },
          "error-callback": () => {
            setCaptchaToken("");
            setCaptchaStatus("CAPTCHA verification failed. Please try again.");
          },
        });
        setCaptchaStatus("Complete the security check.");
      } catch {
        showLoadError();
      }
    };

    script = document.querySelector<HTMLScriptElement>("script[data-caption-turnstile]");
    if (window.turnstile) {
      renderWidget();
    } else {
      if (script && script.dataset.loadFailed === "true") {
        script.remove();
        script = null;
      }
      if (!script) {
        script = document.createElement("script");
        script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
        script.async = true;
        script.defer = true;
        script.dataset.captionTurnstile = "true";
        document.head.appendChild(script);
      }
      script.addEventListener("load", renderWidget);
      script.addEventListener("error", showLoadError);
      timeoutId = setTimeout(() => {
        if (!window.turnstile) {
          if (script) script.dataset.loadFailed = "true";
          showLoadError();
        }
      }, 15000);
      if (window.turnstile) renderWidget();
    }

    return () => {
      cancelled = true;
      if (timeoutId) clearTimeout(timeoutId);
      script?.removeEventListener("load", renderWidget);
      script?.removeEventListener("error", showLoadError);
      if (widgetIdRef.current && window.turnstile) {
        window.turnstile.remove(widgetIdRef.current);
        widgetIdRef.current = null;
      }
    };
  }, [siteKey, captchaRetry]);

  async function generate() {
    if (!file) { setError("Please select a video or audio file first."); return; }
    if (file.size > MAX_FILE_SIZE) { setError("File is larger than 200 MB. Please choose a smaller file."); return; }
    if (!captchaToken) { setError("Please complete the CAPTCHA before uploading."); return; }

    setBusy(true);
    setError("");
    setDone(false);
    setSegments([]);
    setProgress(0);
    setProgressText("Preparing secure upload...");

    try {
      const ticketResponse = await fetch("/api/upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filename: file.name,
          contentType: file.type,
          size: file.size,
          turnstileToken: captchaToken,
        }),
      });
      const ticketData = await readApiJson(ticketResponse, "Upload authorization");
      if (!ticketResponse.ok || !ticketData.uploadId || !ticketData.uploadToken || !ticketData.uploadUrl) {
        const diagnostic = ticketData.diagnostic;
        const detail = diagnostic
          ? ` (workerUrlPresent: ${Boolean(diagnostic.workerUrlPresent)}, workerSecretPresent: ${Boolean(diagnostic.workerSecretPresent)})`
          : "";
        throw new Error(`${ticketData.error || "Could not authorize secure upload."}${detail}`);
      }

      await new Promise<void>((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open("PUT", ticketData.uploadUrl);
        xhr.setRequestHeader("Content-Type", file.type);
        xhr.setRequestHeader("X-Upload-Token", ticketData.uploadToken);
        xhr.upload.onprogress = (event) => {
          if (event.lengthComputable) {
            const percentage = Math.round((event.loaded / event.total) * 100);
            setProgress(Math.min(50, Math.round(percentage / 2)));
            setProgressText(`Uploading your file... ${percentage}%`);
          }
        };
        xhr.onload = () => {
          if (xhr.status >= 200 && xhr.status < 300) {
            resolve();
          } else {
            reject(new Error(`Upload failed (HTTP ${xhr.status}). Please try again.`));
          }
        };
        xhr.onerror = () => reject(new Error("Upload connection failed. Please check your internet and try again."));
        xhr.onabort = () => reject(new Error("Upload was cancelled."));
        xhr.send(file);
      });

      setProgress(50);
      setProgressText("Upload complete. Starting audio processing...");
      const startResponse = await fetch("/api/captions/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ uploadId: ticketData.uploadId, filename: file.name, language }),
      });
      const startData = await readApiJson(startResponse, "Caption processing start");
      if (!startResponse.ok) {
        throw new Error(startData.error || "Could not start caption processing.");
      }

      for (let attempt = 0; attempt < 600; attempt++) {
        await new Promise(resolve => setTimeout(resolve, 3000));
        const statusResponse = await fetch(`/api/captions/${encodeURIComponent(startData.jobId)}`, { cache: "no-store" });
        const statusData = await readApiJson(statusResponse, "Caption processing status");
        if (!statusResponse.ok) throw new Error(statusData.error || "Could not check processing status.");

        setProgress(50 + Math.round((statusData.progress || 0) / 2));
        setProgressText(statusData.message || "Processing your captions...");
        if (statusData.status === "completed") {
          setSegments(statusData.result?.segments || []);
          setDone(true);
          setProgress(100);
          setProgressText("Your captions are ready.");
          break;
        }
        if (statusData.status === "failed") {
          throw new Error(statusData.error || "Caption processing failed.");
        }
        if (attempt === 599) throw new Error("Processing is taking longer than expected. Please try again later.");
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Something went wrong.");
    } finally {
      setBusy(false);
      setCaptchaToken("");
      if (widgetIdRef.current && window.turnstile) window.turnstile.reset(widgetIdRef.current);
    }
  }

  async function downloadCaptionedVideo() {
    if (!file || !isVideoFile || segments.length === 0) return;
    if (!captchaToken) {
      setRenderError("Please complete the CAPTCHA security check before downloading the MP4.");
      return;
    }
    if (file.size > MAX_FILE_SIZE) {
      setRenderError("File is larger than 200 MB.");
      return;
    }

    setRenderBusy(true);
    setRenderError("");
    setRenderStatus("Preparing secure video upload...");

    try {
      const readApiJson = async (response: Response, stage: string) => {
        const body = await response.text();
        try { return JSON.parse(body); }
        catch {
          const preview = body.slice(0, 120).replace(/\s+/g, " ");
          throw new Error(`${stage} returned non-JSON (HTTP ${response.status}): ${preview || "(empty response)"}`);
        }
      };

      const contentType = file.type || (/\.mov$/i.test(file.name) ? "video/quicktime" : "video/mp4");

      const ticketResponse = await fetch("/api/upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filename: file.name,
          contentType,
          size: file.size,
          turnstileToken: captchaToken,
        }),
      });
      const ticketData = await readApiJson(ticketResponse, "Upload authorization");
      if (!ticketResponse.ok || !ticketData.uploadId || !ticketData.uploadToken || !ticketData.uploadUrl) {
        throw new Error(ticketData.error || "Could not authorize video upload.");
      }

      setRenderStatus("Uploading original video...");
      await new Promise<void>((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open("PUT", ticketData.uploadUrl);
        xhr.setRequestHeader("Content-Type", contentType);
        xhr.setRequestHeader("X-Upload-Token", ticketData.uploadToken);
        xhr.upload.onprogress = event => {
          if (event.lengthComputable) {
            setRenderStatus(`Uploading original video... ${Math.round(event.loaded / event.total * 100)}%`);
          }
        };
        xhr.onload = () => {
          if (xhr.status >= 200 && xhr.status < 300) resolve();
          else reject(new Error(`Video upload failed (HTTP ${xhr.status}).`));
        };
        xhr.onerror = () => reject(new Error("Video upload connection failed."));
        xhr.onabort = () => reject(new Error("Video upload was cancelled."));
        xhr.send(file);
      });

      setRenderStatus("Sending your edited captions for rendering...");
      const startResponse = await fetch("/api/captions/render", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ uploadId: ticketData.uploadId, segments }),
      });
      const startData = await readApiJson(startResponse, "MP4 render start");
      if (!startResponse.ok || !startData.renderId || !startData.downloadUrl) {
        throw new Error(startData.error || "Could not start MP4 rendering.");
      }

      let completed = false;
      for (let attempt = 0; attempt < 1200; attempt++) {
        await new Promise(resolve => setTimeout(resolve, 3000));
        const statusResponse = await fetch(
          `/api/captions/render/${encodeURIComponent(startData.renderId)}`,
          { cache: "no-store" }
        );
        const statusData = await readApiJson(statusResponse, "MP4 render status");
        if (!statusResponse.ok) {
          throw new Error(statusData.error || "Could not check MP4 rendering status.");
        }

        setRenderStatus(
          `${statusData.message || "Rendering captioned video..."} ${statusData.progress ?? 0}%`
        );

        if (statusData.status === "completed") {
          completed = true;
          setRenderStatus("MP4 ready. Starting download...");
          window.location.assign(startData.downloadUrl);
          break;
        }
        if (statusData.status === "failed") {
          throw new Error(statusData.error || "MP4 rendering failed.");
        }
      }

      if (!completed) {
        throw new Error("MP4 rendering is taking longer than expected. Please try again later.");
      }
    } catch (reason) {
      setRenderError(reason instanceof Error ? reason.message : "Could not download captioned video.");
      setRenderStatus("");
    } finally {
      setRenderBusy(false);
      setCaptchaToken("");
      if (widgetIdRef.current && window.turnstile) {
        window.turnstile.reset(widgetIdRef.current);
      }
    }
  }

  function download(kind: "srt" | "txt") {
    const content = kind === "srt"
      ? segments.map((s, i) => `${i + 1}\n${stamp(s.start)} --> ${stamp(s.end)}\n${s.text}`).join("\n\n")
      : segments.map(s => s.text).join("\n");
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `captionmitra.${kind}`;
    a.click();
    URL.revokeObjectURL(url);
  }

  return (
    <main className="page">
      <nav className="nav"><div className="brand"><span className="brandIcon"><Captions size={22}/></span> CaptionMitra <b>AI</b></div><span className="navTag">AI VIDEO CAPTIONS</span></nav>
      <section className="hero">
        <div className="eyebrow"><Sparkles size={15}/> YOUR VIDEO, EVERY LANGUAGE</div>
        <h1>Make every word<br/><span>count.</span></h1>
        <p className="sub">Generate accurate subtitles and translate your videos into the languages your audience speaks.</p>
        <div className="languagePills"><span>Hindi</span><span>Marathi</span><span>Hinglish</span><span>English</span></div>
      </section>
      <section className="workspace">
        <div className="sectionHead"><div><h2>Create captions</h2><p>Upload your video or audio and choose your output language.</p></div><div className="step">01 <span>/ 02</span></div></div>
        <label className="uploadBox">
          <input type="file" accept=".mp4,.mov,.mp3,.wav,video/mp4,video/quicktime,audio/mpeg,audio/wav,audio/x-wav" onChange={e => {setFile(e.target.files?.[0] || null); setError(""); setDone(false); setProgress(0);}}/>
          <span className="uploadIcon"><UploadCloud size={27}/></span>
          <strong>{file ? file.name : "Choose a video or audio file"}</strong>
          <small>{file ? `${(file.size / (1024 * 1024)).toFixed(1)} MB selected` : "MP4, MOV, MP3, WAV · Max 200 MB"}</small>
          <span className="browse">Browse files</span>
        </label>
        <div className="formRow">
          <label className="fieldLabel" htmlFor="language"><Languages size={16}/> OUTPUT LANGUAGE</label>
          <select id="language" value={language} onChange={e => setLanguage(e.target.value)} disabled={busy}>{languages.map(l => <option key={l.value} value={l.value}>{l.label}</option>)}</select>
        </div>
        <div className="captchaWrap"><div className="fieldLabel">SECURITY CHECK</div><div ref={captchaRef} className="captchaWidget"/><small role="status">{captchaStatus}</small>{captchaStatus.startsWith("CAPTCHA could not connect") || captchaStatus.startsWith("CAPTCHA verification failed") ? <button type="button" className="captchaRetry" onClick={() => { setCaptchaToken(""); setCaptchaStatus("Retrying security verification..."); setCaptchaRetry(value => value + 1); }}>Retry CAPTCHA</button> : null}</div>
        <button className="generate" onClick={generate} disabled={busy || !siteKey || !captchaToken}>{busy ? <><Loader2 className="spin" size={18}/> Working on your captions...</> : <><Sparkles size={18}/> Generate captions</>}</button>
        {busy && <div className="progressWrap"><div className="progressTrack"><span style={{width: `${progress}%`}}/></div><small>{progressText} · {progress}%</small></div>}
        {error && <div className="error">{error}</div>}
        {done && <div className="success"><CheckCircle2 size={17}/> Captions generated. Review and edit the text below.</div>}
      </section>
      {segments.length > 0 && <section className="results">
        <div className="sectionHead"><div><h2>Your subtitles</h2><p>{segments.length} caption segments · You can edit each line.</p></div></div>
        {segments.map((s,i) => <div className="segment" key={i}><span>{stamp(s.start).slice(0,8)}</span><textarea value={s.text} onChange={e => setSegments(old => old.map((x,j) => j===i ? {...x,text:e.target.value} : x))}/></div>)}
        <div className="downloads">
          <button onClick={() => download("srt")}><Download size={16}/> Download SRT</button>
          <button onClick={() => download("txt")}><Download size={16}/> Download TXT</button>
          {isVideoFile && (
            <button onClick={downloadCaptionedVideo} disabled={renderBusy || busy || !siteKey || !captchaToken}>
              {renderBusy ? <><Loader2 className="spin" size={16}/> Rendering MP4...</> : <><Download size={16}/> Download Captioned Video (MP4)</>}
            </button>
          )}
        </div>
        {isVideoFile && !captchaToken && !renderBusy && (
          <small>Complete the security check above to enable captioned MP4 download.</small>
        )}
        {renderStatus && <div className="progressWrap"><small>{renderStatus}</small></div>}
        {renderError && <div className="error">{renderError}</div>}
      </section>}
      <footer><span>© 2026 CaptionMitra AI</span><span>Made for creators <FileVideo size={14}/></span></footer>
    </main>
  );
}
