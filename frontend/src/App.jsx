import { useState, useRef, useEffect } from "react";
import "./App.css";

const API = "http://127.0.0.1:8000";
const TOKEN_KEY = "tokenwise_token";
const MAX_IMAGE_MB = 5;
let localIdCounter = 0;

// One helper for every backend call. It never throws: it always returns
// { ok, status, data }.
async function request(token, path, { method = "GET", body, form } = {}) {
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  const options = { method, headers };
  if (form) {
    options.body = form;
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  try {
    const res = await fetch(`${API}${path}`, options);
    let data = null;
    try {
      data = await res.json();
    } catch (e) {
      data = null;
    }
    return { ok: res.ok, status: res.status, data };
  } catch (error) {
    return {
      ok: false,
      status: 0,
      data: { detail: "Could not reach the backend. Is uvicorn still running?" },
    };
  }
}

function errorText(res, fallback) {
  const detail = res.data && res.data.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((d) => d.msg).join("; ");
  return fallback;
}

function App() {
  const [token, setToken] = useState(() => localStorage.getItem(TOKEN_KEY));
  const [userEmail, setUserEmail] = useState("");
  const [booting, setBooting] = useState(() => !!localStorage.getItem(TOKEN_KEY));
  const [bootError, setBootError] = useState("");
  const [chats, setChats] = useState([]);
  const [activeChatId, setActiveChatId] = useState(null);
  const [inputText, setInputText] = useState("");
  const [loading, setLoading] = useState(false);
  const [loadingText, setLoadingText] = useState("Working...");
  const [copiedKey, setCopiedKey] = useState(null);
  const [showAnalytics, setShowAnalytics] = useState(false);
  const [analytics, setAnalytics] = useState(null);
  const scrollRef = useRef(null);
  const fileInputRef = useRef(null);

  const activeChat = chats.find((c) => c.id === activeChatId) || null;
  const messages = activeChat ? activeChat.messages : [];

  // Load the user and their saved chats whenever a token is present
  useEffect(() => {
    if (!token) {
      setBooting(false);
      return undefined;
    }
    let cancelled = false;
    (async () => {
      setBooting(true);
      setBootError("");
      const me = await request(token, "/auth/me");
      if (cancelled) return;
      if (!me.ok) {
        if (me.status === 401) {
          localStorage.removeItem(TOKEN_KEY);
          setToken(null);
        } else {
          setBootError(errorText(me, "Could not load your account."));
        }
        setBooting(false);
        return;
      }
      setUserEmail(me.data.email);

      const list = await request(token, "/chats");
      if (cancelled) return;
      if (!list.ok) {
        setBootError(errorText(list, "Could not load your chats."));
        setBooting(false);
        return;
      }
      let loaded = list.data;
      if (loaded.length === 0) {
        const created = await request(token, "/chats", { method: "POST", body: { title: "New chat" } });
        if (created.ok) loaded = [created.data];
      }
      if (cancelled) return;
      setChats(loaded);
      setActiveChatId(loaded.length > 0 ? loaded[0].id : null);
      setBooting(false);
    })();
    return () => {
      cancelled = true;
    };
  }, [token]);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages.length, activeChatId]);

  const handleAuthSuccess = (newToken) => {
    localStorage.setItem(TOKEN_KEY, newToken);
    setBooting(true);
    setToken(newToken);
  };

  const handleLogout = () => {
    localStorage.removeItem(TOKEN_KEY);
    setToken(null);
    setUserEmail("");
    setChats([]);
    setActiveChatId(null);
    setShowAnalytics(false);
    setAnalytics(null);
    setInputText("");
    setBootError("");
  };

  // Calls the backend with the saved token. A 401 means the login expired.
  const call = async (path, options) => {
    const res = await request(token, path, options);
    if (res.status === 401) handleLogout();
    return res;
  };

  const updateChat = (chatId, updater) => {
    setChats((prev) => prev.map((c) => (c.id === chatId ? updater(c) : c)));
  };

  const updateMessage = (chatId, msgId, patch) => {
    updateChat(chatId, (c) => ({
      ...c,
      messages: c.messages.map((m) => (m.id === msgId ? { ...m, ...patch } : m)),
    }));
  };

  // Saves the full message to the database (used when a message changes later)
  const saveMessage = (msg) => {
    const { id, ...data } = msg;
    if (typeof id === "number") {
      call(`/messages/${id}`, { method: "PUT", body: { data } });
    }
  };

  // ----- chats -----

  const handleNewChat = async () => {
    const res = await call("/chats", { method: "POST", body: { title: "New chat" } });
    if (!res.ok) return;
    setChats((prev) => [res.data, ...prev]);
    setActiveChatId(res.data.id);
    setInputText("");
    setShowAnalytics(false);
  };

  const handlePinToggle = async (chat) => {
    updateChat(chat.id, (c) => ({ ...c, pinned: !c.pinned }));
    await call(`/chats/${chat.id}`, { method: "PATCH", body: { pinned: !chat.pinned } });
  };

  const handleDeleteChat = async (chatId) => {
    const res = await call(`/chats/${chatId}`, { method: "DELETE" });
    if (!res.ok) return;
    const remaining = chats.filter((c) => c.id !== chatId);
    if (remaining.length === 0) {
      const created = await call("/chats", { method: "POST", body: { title: "New chat" } });
      if (created.ok) {
        setChats([created.data]);
        setActiveChatId(created.data.id);
      } else {
        setChats([]);
        setActiveChatId(null);
      }
      return;
    }
    setChats(remaining);
    if (activeChatId === chatId) setActiveChatId(remaining[0].id);
  };

  // ----- messages (every message is saved to the database first) -----

  const addMessage = async (chatId, data) => {
    const res = await call(`/chats/${chatId}/messages`, { method: "POST", body: { data } });
    const id = res.ok ? res.data.id : `local-${++localIdCounter}`;
    updateChat(chatId, (c) => ({ ...c, messages: [...c.messages, { ...data, id }] }));
    return id;
  };

  const addUserMessage = async (chat, text) => {
    if (chat.messages.length === 0) {
      const title = text.slice(0, 40) + (text.length > 40 ? "..." : "");
      updateChat(chat.id, (c) => ({ ...c, title }));
      call(`/chats/${chat.id}`, { method: "PATCH", body: { title } });
    }
    await addMessage(chat.id, { role: "user", text });
  };

  const addAssistantMessage = (chatId, data) => addMessage(chatId, { role: "assistant", ...data });

  const addError = (chatId, text) => addAssistantMessage(chatId, { error: text });

  // Shared helper for the four text buttons
  const runRequest = async (path, buildMessage, failText) => {
    const prompt = inputText.trim();
    if (!prompt || loading || !activeChat) return;

    const chat = activeChat;
    setInputText("");
    setLoading(true);
    setLoadingText("Working...");
    try {
      await addUserMessage(chat, prompt);
      const res = await call(path, { method: "POST", body: { prompt } });
      if (!res.ok) {
        await addError(chat.id, errorText(res, failText));
      } else {
        await addAssistantMessage(chat.id, buildMessage(res.data));
      }
    } finally {
      setLoading(false);
    }
  };

  // Arrow = OPTIMIZE ONLY
  const handleOptimizeSend = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    runRequest("/optimize", (data) => ({ type: "optimize", result: data }), "Optimize failed.");
  };

  // Bar-chart = TOKEN & COST CHECK ONLY (no optimization)
  const handleCheckCostOnly = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    runRequest("/token-cost", (data) => ({ type: "cost-only", comparison: data.comparison }), "Cost check failed.");
  };

  // Cube icon = PREDICT RESPONSE COST
  const handlePredictResponse = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    runRequest("/predict-response", (data) => ({ type: "predict", prediction: data }), "Prediction failed.");
  };

  // Split icon = A/B TEST (instant and free: no Gemini call here)
  const handleABTest = (e) => {
    if (e && e.stopPropagation) e.stopPropagation();
    runRequest("/ab-test", (data) => ({ type: "abtest", abData: data, validation: null }), "A/B test failed.");
  };

  // "Validate with Gemini" button inside an A/B result (this uses the API)
  const handleValidate = async (chatId, msg) => {
    updateMessage(chatId, msg.id, { validation: { status: "loading" } });
    const res = await call("/ab-validate", { method: "POST", body: { prompt: msg.abData.original_prompt } });
    if (!res.ok) {
      updateMessage(chatId, msg.id, {
        validation: { status: "error", error: errorText(res, "Validation failed.") },
      });
      return;
    }
    const validation = { status: "done", data: res.data };
    updateMessage(chatId, msg.id, { validation });
    saveMessage({ ...msg, validation });
  };

  // ----- image upload: screenshot of an error -> short prompt -----

  const handleImageFile = async (file) => {
    if (!file || loading || !activeChat) return;
    const chat = activeChat;
    const name = file.name || "pasted image";

    setLoading(true);
    setLoadingText("Reading the image... the first time can take a minute while the OCR model downloads.");
    try {
      await addUserMessage(chat, `Uploaded screenshot: ${name}`);
      if (!file.type.startsWith("image/")) {
        await addError(chat.id, "Please choose an image file (PNG or JPG).");
        return;
      }
      if (file.size > MAX_IMAGE_MB * 1024 * 1024) {
        await addError(chat.id, `The image is larger than ${MAX_IMAGE_MB} MB. Crop it or use a smaller screenshot.`);
        return;
      }
      const form = new FormData();
      form.append("file", file, name);
      const res = await call("/image-to-prompt", { method: "POST", form });
      if (!res.ok) {
        await addError(chat.id, errorText(res, "Could not read the image."));
      } else {
        await addAssistantMessage(chat.id, { type: "image", filename: name, ...res.data });
      }
    } finally {
      setLoading(false);
      setLoadingText("Working...");
    }
  };

  const handleFilePicked = (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = "";
    if (file) handleImageFile(file);
  };

  // Ctrl+V with a screenshot in the clipboard
  const handlePaste = (e) => {
    const items = e.clipboardData ? e.clipboardData.items : [];
    for (let i = 0; i < items.length; i += 1) {
      if (items[i].type && items[i].type.startsWith("image/")) {
        const file = items[i].getAsFile();
        if (file) {
          e.preventDefault();
          handleImageFile(file);
          return;
        }
      }
    }
  };

  // Rebuild the short prompt after the user fixes the OCR text.
  // Returns an error text, or null when it worked.
  const handleRebuild = async (chatId, msg, text) => {
    const res = await call("/compact-from-text", { method: "POST", body: { prompt: text } });
    if (!res.ok) return errorText(res, "Could not rebuild the prompt.");
    updateMessage(chatId, msg.id, res.data);
    saveMessage({ ...msg, ...res.data });
    return null;
  };

  // ----- analytics and small helpers -----

  const handleOpenAnalytics = async () => {
    setShowAnalytics(true);
    const res = await call("/analytics");
    setAnalytics(res.ok ? res.data : null);
  };

  const handleKeyDown = (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleOptimizeSend();
    }
  };

  const handleCopy = (key, text) => {
    navigator.clipboard.writeText(text);
    setCopiedKey(key);
    setTimeout(() => setCopiedKey(null), 2000);
  };

  // ----- screens -----

  if (!token) {
    return <AuthScreen onAuth={handleAuthSuccess} />;
  }

  if (booting) {
    return <div className="boot-screen">Loading your chats...</div>;
  }

  if (bootError) {
    return (
      <div className="boot-screen">
        <p className="error-text">{bootError}</p>
        <div className="boot-actions">
          <button type="button" className="validate-btn" onClick={() => window.location.reload()}>
            Try again
          </button>
          <button type="button" className="link-btn" onClick={handleLogout}>
            Log out
          </button>
        </div>
      </div>
    );
  }

  const pinnedChats = chats.filter((c) => c.pinned);
  const recentChats = chats.filter((c) => !c.pinned);
  const modelLabels = { gpt4: "GPT-4", claude: "Claude", gemini: "Gemini" };
  const levelLabels = { light: "Light", moderate: "Moderate", aggressive: "Aggressive" };

  return (
    <div className="shell">
      <div className="sidebar">
        <button type="button" className="new-chat-btn" onClick={handleNewChat}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <line x1="12" y1="5" x2="12" y2="19" />
            <line x1="5" y1="12" x2="19" y2="12" />
          </svg>
          New chat
        </button>

        <button type="button" className="analytics-nav-btn" onClick={handleOpenAnalytics}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <line x1="18" y1="20" x2="18" y2="10" />
            <line x1="12" y1="20" x2="12" y2="4" />
            <line x1="6" y1="20" x2="6" y2="14" />
          </svg>
          Analytics
        </button>

        {pinnedChats.length > 0 && (
          <>
            <div className="sidebar-label">Pinned</div>
            {pinnedChats.map((chat) => (
              <ChatItem
                key={chat.id}
                chat={chat}
                active={chat.id === activeChatId && !showAnalytics}
                onClick={() => { setActiveChatId(chat.id); setShowAnalytics(false); }}
                onPinToggle={() => handlePinToggle(chat)}
                onDelete={() => handleDeleteChat(chat.id)}
              />
            ))}
          </>
        )}

        <div className="sidebar-label">Recent</div>
        {recentChats.map((chat) => (
          <ChatItem
            key={chat.id}
            chat={chat}
            active={chat.id === activeChatId && !showAnalytics}
            onClick={() => { setActiveChatId(chat.id); setShowAnalytics(false); }}
            onPinToggle={() => handlePinToggle(chat)}
            onDelete={() => handleDeleteChat(chat.id)}
          />
        ))}

        <div className="sidebar-footer">
          <span className="user-email" title={userEmail}>{userEmail}</span>
          <button type="button" className="link-btn" onClick={handleLogout}>
            Log out
          </button>
        </div>
      </div>

      <div className="main">
        <div className="main-header">{showAnalytics ? "Analytics" : "TokenWise"}</div>

        {showAnalytics ? (
          <AnalyticsPanel data={analytics} />
        ) : (
          <>
            <div className="messages" ref={scrollRef}>
              {messages.length === 0 && (
                <div className="empty-state">
                  <h2>TokenWise</h2>
                  <p>
                    Paste a prompt below to optimize it, check its cost, predict the response cost, or run an A/B test.
                    You can also upload or paste a screenshot of an error to get a short prompt.
                  </p>
                </div>
              )}

              {messages.map((msg) =>
                msg.role === "user" ? (
                  <div key={msg.id} className="msg-row user-row">
                    <div className="msg-bubble user-bubble">{msg.text}</div>
                  </div>
                ) : (
                  <div key={msg.id} className="msg-row assistant-row">
                    <div className="msg-bubble assistant-bubble">
                      {msg.error ? (
                        <p className="error-text">{msg.error}</p>
                      ) : msg.type === "predict" ? (
                        <>
                          <p className="section-label">Predicted response cost (GPT-4)</p>
                          <div className="stat-grid">
                            <div className="stat">
                              <span className="stat-label">Input tokens</span>
                              <span className="stat-value">{msg.prediction.input_tokens}</span>
                            </div>
                            <div className="stat">
                              <span className="stat-label">Predicted output</span>
                              <span className="stat-value">{msg.prediction.predicted_output_tokens}</span>
                            </div>
                            <div className="stat">
                              <span className="stat-label">Range</span>
                              <span className="stat-value">{msg.prediction.predicted_range_low}–{msg.prediction.predicted_range_high}</span>
                            </div>
                            <div className="stat">
                              <span className="stat-label">Total tokens</span>
                              <span className="stat-value">{msg.prediction.total_tokens}</span>
                            </div>
                          </div>
                          <table className="compare-table">
                            <tbody>
                              <tr><td>Input cost</td><td>${msg.prediction.input_cost_usd}</td></tr>
                              <tr><td>Output cost (predicted)</td><td>${msg.prediction.output_cost_usd}</td></tr>
                              <tr><td><b>Total cost</b></td><td><b>${msg.prediction.total_cost_usd} / ₹{msg.prediction.total_cost_inr}</b></td></tr>
                            </tbody>
                          </table>
                        </>
                      ) : msg.type === "abtest" ? (
                        <ABTestView
                          msg={msg}
                          levelLabels={levelLabels}
                          copiedKey={copiedKey}
                          onCopy={handleCopy}
                          onValidate={() => handleValidate(activeChatId, msg)}
                        />
                      ) : msg.type === "image" ? (
                        <ImageResultView
                          msg={msg}
                          copiedKey={copiedKey}
                          onCopy={handleCopy}
                          onRebuild={(text) => handleRebuild(activeChatId, msg, text)}
                        />
                      ) : msg.type === "cost-only" ? (
                        <>
                          <p className="section-label">Token & cost check (no optimization applied)</p>
                          <CompareTable comparison={msg.comparison} modelLabels={modelLabels} />
                        </>
                      ) : (
                        <>
                          <div className="optimized-row">
                            <p className="optimized-text">{msg.result.optimized_prompt}</p>
                            <CopyButton
                              copied={copiedKey === String(msg.id)}
                              title="Copy optimized prompt"
                              onClick={() => handleCopy(String(msg.id), msg.result.optimized_prompt)}
                            />
                          </div>
                          {copiedKey === String(msg.id) && <p className="copied-label">Copied to clipboard</p>}

                          <div className="stat-grid">
                            <div className="stat">
                              <span className="stat-label">Original tokens</span>
                              <span className="stat-value">{msg.result.original_tokens}</span>
                            </div>
                            <div className="stat">
                              <span className="stat-label">Optimized tokens</span>
                              <span className="stat-value">{msg.result.optimized_tokens}</span>
                            </div>
                            <div className="stat">
                              <span className="stat-label">Saved</span>
                              <span className="stat-value saved">{msg.result.percent_saved}%</span>
                            </div>
                            <div className="stat">
                              <span className="stat-label">Meaning preserved</span>
                              <span className="stat-value">{msg.result.meaning_preserved}%</span>
                            </div>
                          </div>
                        </>
                      )}
                    </div>
                  </div>
                )
              )}

              {loading && (
                <div className="msg-row assistant-row">
                  <div className="msg-bubble assistant-bubble typing">{loadingText}</div>
                </div>
              )}
            </div>

            <div className="input-bar-wrapper">
              <div className="input-bar">
                <textarea
                  value={inputText}
                  onChange={(e) => setInputText(e.target.value)}
                  onKeyDown={handleKeyDown}
                  onPaste={handlePaste}
                  placeholder="Paste your prompt here, or paste a screenshot of an error..."
                  rows={1}
                />
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="image/*"
                  className="hidden-input"
                  onChange={handleFilePicked}
                />
                <button
                  type="button"
                  className="image-btn"
                  title="Upload a screenshot of an error"
                  onClick={() => fileInputRef.current && fileInputRef.current.click()}
                  disabled={loading || !activeChat}
                >
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <rect x="3" y="3" width="18" height="18" rx="2" />
                    <circle cx="8.5" cy="8.5" r="1.5" />
                    <polyline points="21 15 16 10 5 21" />
                  </svg>
                </button>
                <button
                  type="button"
                  className="cost-only-btn"
                  title="Check token & cost only (no optimization)"
                  onClick={handleCheckCostOnly}
                  disabled={loading || !inputText.trim()}
                >
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <line x1="12" y1="20" x2="12" y2="10" />
                    <line x1="18" y1="20" x2="18" y2="4" />
                    <line x1="6" y1="20" x2="6" y2="16" />
                  </svg>
                </button>
                <button
                  type="button"
                  className="predict-btn"
                  title="Predict response cost (input + output)"
                  onClick={handlePredictResponse}
                  disabled={loading || !inputText.trim()}
                >
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z" />
                    <polyline points="3.27 6.96 12 12.01 20.73 6.96" />
                    <line x1="12" y1="22.08" x2="12" y2="12" />
                  </svg>
                </button>
                <button
                  type="button"
                  className="abtest-btn"
                  title="A/B test (light / moderate / aggressive)"
                  onClick={handleABTest}
                  disabled={loading || !inputText.trim()}
                >
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M8 3v18" />
                    <path d="M16 3v18" />
                    <path d="M3 8h5" />
                    <path d="M16 8h5" />
                    <path d="M3 16h5" />
                    <path d="M16 16h5" />
                  </svg>
                </button>
                <button
                  type="button"
                  className="send-btn"
                  title="Optimize prompt"
                  onClick={handleOptimizeSend}
                  disabled={loading || !inputText.trim()}
                >
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="white" strokeWidth="2.5">
                    <line x1="12" y1="19" x2="12" y2="5" />
                    <polyline points="5 12 12 5 19 12" />
                  </svg>
                </button>
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

function AuthScreen({ onAuth }) {
  const [mode, setMode] = useState("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const isLogin = mode === "login";

  const submit = async (e) => {
    e.preventDefault();
    if (busy) return;
    setError("");
    setBusy(true);
    const res = await request(null, isLogin ? "/auth/login" : "/auth/register", {
      method: "POST",
      body: { email, password },
    });
    setBusy(false);
    if (!res.ok) {
      setError(errorText(res, "Something went wrong. Please try again."));
    } else {
      onAuth(res.data.token);
    }
  };

  const switchMode = () => {
    setMode(isLogin ? "register" : "login");
    setError("");
  };

  return (
    <div className="auth-wrapper">
      <form className="auth-card" onSubmit={submit}>
        <div className="auth-logo">T</div>
        <h2>TokenWise</h2>
        <p className="auth-sub">
          {isLogin ? "Log in to see your saved chats." : "Create an account to save your chats."}
        </p>

        <label className="auth-label" htmlFor="auth-email">Email</label>
        <input
          id="auth-email"
          className="auth-input"
          type="email"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          autoComplete="email"
          required
        />

        <label className="auth-label" htmlFor="auth-password">Password</label>
        <input
          id="auth-password"
          className="auth-input"
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          autoComplete={isLogin ? "current-password" : "new-password"}
          minLength={isLogin ? undefined : 6}
          required
        />
        {!isLogin && <p className="auth-hint">Use at least 6 characters.</p>}

        {error && <p className="error-text auth-error">{error}</p>}

        <button type="submit" className="auth-submit" disabled={busy}>
          {busy ? "Please wait..." : isLogin ? "Log in" : "Create account"}
        </button>

        <p className="auth-switch">
          {isLogin ? "New here?" : "Already have an account?"}{" "}
          <button type="button" className="link-btn" onClick={switchMode}>
            {isLogin ? "Create an account" : "Log in"}
          </button>
        </p>
      </form>

      <div className="auth-hero">
        <p className="auth-hero-title">
          Spend fewer tokens.
          <br />
          <span>Keep the meaning.</span>
        </p>
        <p className="auth-hero-sub">
          Optimize prompts, predict costs and test versions before you pay for them.
        </p>
        <div className="auth-hero-chips">
          <span>Prompt optimizer</span>
          <span>Cost predictor</span>
          <span>A/B testing</span>
          <span>Error screenshots</span>
        </div>
      </div>
    </div>
  );
}

function CopyButton({ copied, title, onClick }) {
  return (
    <button type="button" className="copy-btn" title={title} onClick={onClick}>
      {copied ? (
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#047857" strokeWidth="2.5">
          <polyline points="20 6 9 17 4 12" />
        </svg>
      ) : (
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#666" strokeWidth="2">
          <rect x="9" y="9" width="13" height="13" rx="2" />
          <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
        </svg>
      )}
    </button>
  );
}

function ImageResultView({ msg, copiedKey, onCopy, onRebuild }) {
  const [text, setText] = useState(msg.extracted_text || "");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const key = `${msg.id}-compact`;
  const d = msg.detected || {};
  const chips = [
    d.language,
    d.error_type,
    d.file ? (d.line ? `${d.file}:${d.line}` : d.file) : null,
  ].filter(Boolean);

  const rebuild = async () => {
    if (busy || !text.trim()) return;
    setBusy(true);
    setErr("");
    const problem = await onRebuild(text);
    if (problem) setErr(problem);
    setBusy(false);
  };

  return (
    <>
      <p className="section-label">
        Screenshot read: {msg.filename}
        {msg.ocr_confidence !== undefined && msg.ocr_confidence !== null
          ? ` (text recognition confidence ${msg.ocr_confidence}%)`
          : ""}
      </p>

      {!msg.found_error && (
        <p className="img-warning">
          No clear error line was found, so the last lines were used. Edit the text below and press Rebuild prompt.
        </p>
      )}

      <div className="ab-card ab-card-best">
        <div className="ab-card-header">
          <span className="ab-card-title">Short prompt</span>
        </div>
        <div className="ab-text-row">
          <p className="ab-card-text">{msg.compact_prompt}</p>
          <CopyButton
            copied={copiedKey === key}
            title="Copy the short prompt"
            onClick={() => onCopy(key, msg.compact_prompt)}
          />
        </div>
        {copiedKey === key && <p className="copied-label">Copied to clipboard</p>}

        {chips.length > 0 && (
          <div className="chip-row">
            {chips.map((c) => (
              <span key={c} className="chip">{c}</span>
            ))}
          </div>
        )}

        <div className="ab-card-stats">
          <span><b>{msg.raw_tokens}</b> tokens in the screenshot text</span>
          <span><b>{msg.compact_tokens}</b> tokens in the short prompt</span>
          <span className="saved"><b>{msg.percent_saved}%</b> saved</span>
        </div>
      </div>

      <label className="img-label" htmlFor={`ocr-${msg.id}`}>
        Text read from the image. Fix any mistakes, then rebuild.
      </label>
      <textarea
        id={`ocr-${msg.id}`}
        className="img-textarea"
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={6}
      />
      <div className="ab-validate">
        <button type="button" className="validate-btn" onClick={rebuild} disabled={busy || !text.trim()}>
          {busy ? "Rebuilding..." : "Rebuild prompt"}
        </button>
        <span className="ab-hint">Screenshots can contain passwords or API keys. Check the text before you share it.</span>
      </div>
      {err && <p className="error-text ab-error">{err}</p>}
    </>
  );
}

function ABTestView({ msg, levelLabels, copiedKey, onCopy, onValidate }) {
  const v = msg.validation;
  const validated = v && v.status === "done";
  const best =
    validated && v.data.recommended_level ? v.data.recommended_level : msg.abData.recommended_level;
  const hasFailed = validated && v.data.candidates.some((c) => c.error);

  return (
    <>
      <p className="section-label">
        A/B test. The original prompt is {msg.abData.original_tokens} tokens. Copy the version you want.
      </p>

      {msg.abData.candidates.map((c) => {
        const vc = validated ? v.data.candidates.find((x) => x.level === c.level) : null;
        const key = `${msg.id}-${c.level}`;
        return (
          <div key={c.level} className={`ab-card ${c.level === best ? "ab-card-best" : ""}`}>
            <div className="ab-card-header">
              <span className="ab-card-title">
                {levelLabels[c.level]}
                {c.level === best && <span className="ab-badge">Best</span>}
              </span>
            </div>

            <div className="ab-text-row">
              <p className="ab-card-text">{c.text}</p>
              <CopyButton
                copied={copiedKey === key}
                title={`Copy the ${levelLabels[c.level]} version`}
                onClick={() => onCopy(key, c.text)}
              />
            </div>
            {copiedKey === key && <p className="copied-label">Copied to clipboard</p>}

            <div className="ab-card-stats">
              <span><b>{c.tokens}</b> tokens</span>
              <span className="saved"><b>{c.percent_saved}%</b> saved</span>
              <span><b>{c.prompt_similarity}%</b> prompt similarity</span>
              {vc && vc.answer_similarity !== null && (
                <span><b>{vc.answer_similarity}%</b> answer similarity</span>
              )}
            </div>

            {vc && vc.error && <p className="error-text ab-error">{vc.error}</p>}
            {vc && vc.response_preview && (
              <p className="ab-response">Gemini's answer: {vc.response_preview}...</p>
            )}
          </div>
        );
      })}

      <p className="ab-note">
        Best = most tokens saved while staying at or above 90% similarity. If none reaches 90%, the most similar version is highlighted.
      </p>

      <div className="ab-validate">
        {(!v || v.status === "error") && (
          <>
            {v && v.status === "error" && <p className="error-text ab-error">{v.error}</p>}
            <button type="button" className="validate-btn" onClick={onValidate}>
              {v ? "Try again" : "Validate with Gemini"}
            </button>
            {!v && (
              <span className="ab-hint">
                Sends the original and the 3 versions to Gemini (up to 4 free-tier calls) and compares the real answers.
              </span>
            )}
          </>
        )}

        {v && v.status === "loading" && (
          <span className="ab-hint">Asking Gemini... this can take 10 to 20 seconds.</span>
        )}

        {validated && hasFailed && (
          <button type="button" className="validate-btn" onClick={onValidate}>
            Retry the failed ones
          </button>
        )}

        {validated && (
          <span className="ab-hint">Used {v.data.api_calls_used} Gemini call(s) this time.</span>
        )}
      </div>
    </>
  );
}

function CompareTable({ comparison, modelLabels }) {
  return (
    <table className="compare-table">
      <thead>
        <tr>
          <th>Model</th>
          <th>Tokens</th>
          <th>Cost (USD)</th>
          <th>Cost (INR)</th>
        </tr>
      </thead>
      <tbody>
        {comparison.map((row) => (
          <tr key={row.model}>
            <td>{modelLabels[row.model]}</td>
            <td>{row.tokens}</td>
            <td>${row.estimated_cost_usd}</td>
            <td>₹{row.estimated_cost_inr}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function AnalyticsPanel({ data }) {
  if (!data) {
    return (
      <div className="analytics-wrapper">
        <p className="error-text">Could not load analytics. Is uvicorn still running?</p>
      </div>
    );
  }

  if (data.total_optimizations === 0) {
    return (
      <div className="analytics-wrapper">
        <div className="empty-state">
          <h2>No data yet</h2>
          <p>Run a few optimizations from the Optimize button first. Analytics will appear here.</p>
        </div>
      </div>
    );
  }

  return (
    <div className="analytics-wrapper">
      <div className="analytics-grid">
        <div className="analytics-card">
          <span className="stat-label">Total optimizations</span>
          <span className="analytics-value">{data.total_optimizations}</span>
        </div>
        <div className="analytics-card">
          <span className="stat-label">Total tokens saved</span>
          <span className="analytics-value saved">{data.total_tokens_saved}</span>
        </div>
        <div className="analytics-card">
          <span className="stat-label">Avg. % saved</span>
          <span className="analytics-value saved">{data.avg_percent_saved}%</span>
        </div>
        <div className="analytics-card">
          <span className="stat-label">Avg. meaning preserved</span>
          <span className="analytics-value">{data.avg_meaning_preserved}%</span>
        </div>
      </div>

      <p className="section-label" style={{ marginTop: "24px" }}>Recent optimizations</p>
      <table className="compare-table">
        <thead>
          <tr>
            <th>Prompt</th>
            <th>Original</th>
            <th>Optimized</th>
            <th>Saved</th>
          </tr>
        </thead>
        <tbody>
          {data.recent.map((h, i) => (
            <tr key={i}>
              <td className="history-prompt">
                {h.original_prompt.slice(0, 50)}{h.original_prompt.length > 50 ? "..." : ""}
              </td>
              <td>{h.original_tokens}</td>
              <td>{h.optimized_tokens}</td>
              <td>{h.percent_saved}%</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ChatItem({ chat, active, onClick, onPinToggle, onDelete }) {
  return (
    <div className={`chat-item ${active ? "chat-item-active" : ""}`} onClick={onClick}>
      <span className="chat-item-title">{chat.title}</span>
      <div className="chat-item-actions">
        <button
          type="button"
          className="icon-btn"
          title={chat.pinned ? "Unpin" : "Pin"}
          onClick={(e) => { e.stopPropagation(); onPinToggle(); }}
        >
          <svg width="13" height="13" viewBox="0 0 24 24" fill={chat.pinned ? "currentColor" : "none"} stroke="currentColor" strokeWidth="2">
            <path d="M12 2l1.5 5.5L19 9l-5 3.5L15 18l-3-3.5L9 18l1-5.5L5 9l5.5-1.5z" />
          </svg>
        </button>
        <button
          type="button"
          className="icon-btn delete-btn"
          title="Delete chat"
          onClick={(e) => { e.stopPropagation(); if (window.confirm("Delete this chat?")) onDelete(); }}
        >
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <polyline points="3 6 5 6 21 6" />
            <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
          </svg>
        </button>
      </div>
    </div>
  );
}

export default App;