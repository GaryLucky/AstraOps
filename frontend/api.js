const root = "/api/v1";

async function request(path, data) {
  const options = data === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data),
  };
  const response = await fetch(root + path, options);
  const result = await response.json();
  if (!response.ok) {
    throw Object.assign(new Error(result.message || "服务暂不可用"), {
      status: response.status,
      code: result.code,
    });
  }
  return result;
}

export const api = {
  health: () => request("/health"),
  sessions: () => request("/sessions"),
  create: () => request("/sessions", {}),
  detail: (threadId) => request("/sessions/detail?" + new URLSearchParams({thread_id: threadId})),
  chat: (threadId, prompt) => request("/chat", {thread_id: threadId, prompt}),
  approve: (threadId, interruptId, approved) => request("/chat/approval", {
    thread_id: threadId, interrupt_id: interruptId, approved,
  }),
  poll: (threadId) => request("/chat/poll", {thread_id: threadId}),
};
