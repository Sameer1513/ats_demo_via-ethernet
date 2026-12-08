const ATS_ORIGINS = [
  "http://127.0.0.1:5000",
  "http://localhost:5000",
];

async function requestAts(path, options) {
  const errors = [];
  for (const origin of ATS_ORIGINS) {
    try {
      const response = await fetch(`${origin}${path}`, {
        cache: "no-store",
        ...options,
      });
      const data = await response.json();
      if (!response.ok) {
        return { ok: false, error: data.error || `ATS returned HTTP ${response.status}` };
      }
      return { ok: true, data };
    } catch (error) {
      errors.push(error.message || String(error));
    }
  }
  return { ok: false, error: `Cannot reach ATS on localhost:5000 (${errors.join("; ")})` };
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const pageUrl = sender.tab && sender.tab.url;
  if (!pageUrl) {
    return false;
  }
  const parsedPageUrl = new URL(pageUrl);
  if (
    parsedPageUrl.origin !== "http://192.168.7.2:8080" ||
    parsedPageUrl.pathname !== "/calibration.html"
  ) {
    return false;
  }

  if (message.type === "read-offset-status") {
    requestAts("/api/mvbcm/offset-calibration/status")
      .then(sendResponse);
    return true;
  }

  if (message.type === "report-offset-event") {
    requestAts("/api/mvbcm/offset-calibration/browser-event", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(message.event),
    }).then(sendResponse);
    return true;
  }

  return false;
});
