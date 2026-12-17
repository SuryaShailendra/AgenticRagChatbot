import { useEffect, useRef, useState } from "react";
import {
  Bot, Database, ExternalLink, Filter, Loader2, Search, Send, Ticket, User, Zap,
} from "lucide-react";

// Empty means same-origin. In the container image nginx proxies /api to the
// backend; on AWS CloudFront serves this bundle and routes /api/* to the API
// Gateway as a second origin, so the browser never makes a cross-origin call.
// Only a local `vite dev` against a separately-run backend needs the fallback.
const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";

const SOURCES = [
  { value: "", label: "All sources" },
  { value: "confluence", label: "Confluence" },
  { value: "jira", label: "Jira" },
  { value: "document", label: "Documents" },
];

function Citations({ citations }) {
  if (!citations?.length) return null;
  return (
    <ol className="citations">
      {citations.map((c) => (
        <li key={c.chunk_id}>
          <span className="citation-marker">[{c.marker}]</span>
          <span className="citation-title">{c.title}</span>
          <span className="citation-meta">
            {c.source}:{c.source_id} · {c.score.toFixed(3)}
          </span>
          {c.url && !c.url.startsWith("s3://") && (
            <a href={c.url} target="_blank" rel="noreferrer noopener" aria-label={`Open ${c.title}`}>
              <ExternalLink size={12} />
            </a>
          )}
        </li>
      ))}
    </ol>
  );
}

function JiraIssues({ issues }) {
  if (!issues?.length) return null;
  return (
    <ol className="citations jira-issues">
      {issues.map((issue) => (
        <li key={issue.key}>
          <span className="citation-marker">{issue.key}</span>
          <span className="citation-title">{issue.summary || issue.service}</span>
          <span className="citation-meta">
            {issue.status} · {issue.priority} · {issue.team}
            {issue.updated_at && ` · updated ${issue.updated_at.slice(0, 10)}`}
          </span>
          {issue.url && (
            <a href={issue.url} target="_blank" rel="noreferrer noopener" aria-label={`Open ${issue.key}`}>
              <ExternalLink size={12} />
            </a>
          )}
        </li>
      ))}
    </ol>
  );
}

function Message({ message }) {
  return (
    <div className={`message ${message.role}`}>
      <span className="avatar">
        {message.role === "user" ? <User size={14} /> : <Bot size={14} />}
      </span>
      <div className="bubble-wrap">
        <div className={`bubble ${message.isError ? "error" : ""}`}>{message.text}</div>
        {message.role === "assistant" && !message.isError && (
          <>
            <Citations citations={message.citations} />
            <JiraIssues issues={message.jiraIssues} />
            <div className="message-meta">
              {message.route === "jira" ? (
                <span className="tag route-jira"><Zap size={11} /> live Jira</span>
              ) : (
                <span className="tag route-rag"><Database size={11} /> retrieval</span>
              )}
              {message.grounded === false && (
                <span className="tag warn">ungrounded</span>
              )}
              {message.retrieved > 0 && (
                <span>
                  {message.retrieved} {message.route === "jira" ? "issues found" : "chunks retrieved"}
                </span>
              )}
              {message.rewrittenQuery && (
                <span title={message.rewrittenQuery}>query rewritten</span>
              )}
              {message.timings?.generate != null && (
                <span>{message.timings.generate} ms generate</span>
              )}
              {message.cost > 0 && <span>${message.cost.toFixed(5)}</span>}
            </div>
          </>
        )}
      </div>
    </div>
  );
}

export default function App() {
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [source, setSource] = useState("");
  const [loading, setLoading] = useState(false);
  const [health, setHealth] = useState(null);
  const endRef = useRef(null);

  const refreshHealth = () =>
    fetch(`${API_BASE}/api/health`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error("health check failed"))))
      .then(setHealth)
      .catch(() => setHealth(null));

  useEffect(() => {
    refreshHealth();
  }, []);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, loading]);

  async function submit(event) {
    event.preventDefault();
    const question = input.trim();
    if (!question || loading) return;

    // Send prior turns so the backend can resolve follow-ups like "what about
    // its latency budget?" into a standalone retrieval query.
    const history = messages
      .filter((m) => !m.isError)
      .slice(-6)
      .map((m) => ({ role: m.role, content: m.text }));

    setMessages((prev) => [...prev, { role: "user", text: question }]);
    setInput("");
    setLoading(true);

    try {
      const response = await fetch(`${API_BASE}/api/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: question, history, source: source || null }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "Request failed");

      setMessages((prev) => [
        ...prev,
        {
          role: "assistant",
          text: data.answer,
          citations: data.citations,
          jiraIssues: data.jira_issues,
          route: data.route,
          retrieved: data.retrieved,
          grounded: data.grounded,
          rewrittenQuery: data.rewritten_query,
          timings: data.timings_ms,
          cost: data.usage?.total_cost_usd ?? 0,
        },
      ]);
    } catch (error) {
      setMessages((prev) => [
        ...prev,
        { role: "assistant", text: error.message, isError: true },
      ]);
    } finally {
      setLoading(false);
    }
  }

  const chunks = health?.vector_store?.chunks ?? 0;
  const online = Boolean(health?.providers?.bedrock);

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <Search size={18} />
          <span>FlexPal</span>
          <small>agentic RAG over internal documentation</small>
        </div>
        <div className="status-group">
          <span className="pill">
            <Database size={12} />
            {chunks.toLocaleString()} chunks indexed
          </span>
          <span className={`pill ${online ? "online" : "offline"}`}>
            <span className="dot" />
            {online ? health.answer_model?.replace("us.anthropic.", "") : "Bedrock unavailable"}
          </span>
        </div>
      </header>

      <main>
        <div className="chat">
          {messages.length === 0 && (
            <div className="empty">
              <Bot size={28} />
              <h2>Ask about the indexed corpus</h2>
              <p>
                Answers are generated only from retrieved documents, and every claim
                carries a citation back to its source. If nothing relevant is indexed,
                FlexPal says so rather than guessing.
              </p>
              {chunks === 0 && (
                <p className="hint">
                  The index is empty. Run <code>python -m app.cli ingest</code> to load
                  the simulated corpus.
                </p>
              )}
            </div>
          )}

          {messages.map((message, index) => (
            <Message key={index} message={message} />
          ))}

          {loading && (
            <div className="message assistant">
              <span className="avatar"><Bot size={14} /></span>
              <div className="bubble loading">
                <Loader2 size={13} className="spin" /> retrieving and generating…
              </div>
            </div>
          )}
          <div ref={endRef} />
        </div>

        <form className="composer" onSubmit={submit}>
          <label className="source-filter">
            <Filter size={13} />
            <select value={source} onChange={(e) => setSource(e.target.value)} aria-label="Filter by source">
              {SOURCES.map((s) => (
                <option key={s.value} value={s.value}>{s.label}</option>
              ))}
            </select>
          </label>
          <input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="e.g. what availability target does checkout-api-003 have?"
            aria-label="Ask a question"
            maxLength={4000}
          />
          <button type="submit" disabled={!input.trim() || loading} aria-label="Send">
            <Send size={16} />
          </button>
        </form>
      </main>
    </div>
  );
}
