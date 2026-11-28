(() => {
  const worker = new Worker(new URL("pages-worker.js", document.currentScript.src));
  const requests = new Map();
  let nextId = 0;
  let failure;
  worker.onmessage = ({data: {id, event}}) => {
    const request = requests.get(id);
    if (!request) return;
    if (request.stream) {
      request.controller.enqueue(new TextEncoder().encode(`${JSON.stringify(event)}\n`));
      if (event.type === "result" || event.type === "error") {
        request.controller.close();
        requests.delete(id);
      }
    } else if (event.type === "result" || event.type === "error") {
      request.resolve(new Response(JSON.stringify(event.type === "error" ? {error: event.error} : event.data), {
        status: event.type === "error" ? 400 : 200,
        headers: {"Content-Type": "application/json"},
      }));
      requests.delete(id);
    }
  };
  worker.onerror = event => {
    failure = new Error(`Browser analysis failed: ${event.message}`);
    for (const request of requests.values()) {
      if (request.stream) request.controller.error(failure);
      else request.reject(failure);
    }
    requests.clear();
  };
  window.pagesFetch = (endpoint, options) => {
    if (failure) return Promise.reject(failure);
    const id = ++nextId;
    if (endpoint === "/api/analyze/stream") {
      const body = new ReadableStream({
        start(controller) {
          requests.set(id, {stream: true, controller});
          worker.postMessage({id, endpoint, payload: options.body});
        },
        cancel() { requests.delete(id); },
      });
      return Promise.resolve(new Response(body, {headers: {"Content-Type": "application/x-ndjson"}}));
    }
    return new Promise((resolve, reject) => {
      requests.set(id, {resolve, reject});
      worker.postMessage({id, endpoint, payload: options.body});
    });
  };
})();
