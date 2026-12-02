/**
 * Spec-compliant Server-Sent Events (SSE) parser supporting arbitrary chunk splits,
 * CRLF/LF/CR line endings, multi-line data fields, and named UI chat events
 * (meta, thought, delta, done, cancelled, error).
 */

export function createSseParser(onEvent) {
  let buffer = "";
  let eventName = "";
  let dataLines = [];
  let lastEventId = undefined;

  function dispatch() {
    if (dataLines.length === 0 && !eventName) {
      return;
    }
    const rawData = dataLines.join("\n");
    const event = eventName || "message";
    let parsed = null;
    let parseError = null;

    if (rawData.length > 0 && rawData !== "[DONE]") {
      try {
        parsed = JSON.parse(rawData);
      } catch (err) {
        parseError = err instanceof Error ? err.message : String(err);
      }
    }

    const evtObj = {
      event,
      rawData,
      data: parsed,
      parseError,
      id: lastEventId,
    };

    eventName = "";
    dataLines = [];
    onEvent(evtObj);
  }

  function processLine(line) {
    if (line === "") {
      dispatch();
      return;
    }
    if (line.startsWith(":")) {
      return;
    }
    const colonIdx = line.indexOf(":");
    let field = line;
    let value = "";
    if (colonIdx !== -1) {
      field = line.slice(0, colonIdx);
      value = line.slice(colonIdx + 1);
      if (value.startsWith(" ")) {
        value = value.slice(1);
      }
    }

    if (field === "event") {
      eventName = value;
    } else if (field === "data") {
      dataLines.push(value);
    } else if (field === "id") {
      if (!value.includes("\0")) {
        lastEventId = value;
      }
    }
  }

  function drainBuffer(flushing) {
    let idx = 0;
    while (idx < buffer.length) {
      let nlIdx = -1;
      for (let i = idx; i < buffer.length; i += 1) {
        const ch = buffer[i];
        if (ch === "\n" || ch === "\r") {
          nlIdx = i;
          break;
        }
      }
      if (nlIdx === -1) {
        break;
      }
      if (buffer[nlIdx] === "\r" && nlIdx === buffer.length - 1 && !flushing) {
        // Wait for next chunk in case this is a split \r\n sequence.
        break;
      }
      const line = buffer.slice(idx, nlIdx);
      if (buffer[nlIdx] === "\r" && buffer[nlIdx + 1] === "\n") {
        idx = nlIdx + 2;
      } else {
        idx = nlIdx + 1;
      }
      processLine(line);
    }
    if (idx > 0) {
      buffer = buffer.slice(idx);
    }
  }

  return {
    feed(chunkText) {
      if (typeof chunkText !== "string" || chunkText.length === 0) {
        return;
      }
      // Strip UTF-8 BOM only if at very beginning and parser has no prior state.
      let text = chunkText;
      if (buffer.length === 0 && dataLines.length === 0 && !eventName && text.charCodeAt(0) === 0xfeff) {
        text = text.slice(1);
      }
      buffer += text;
      drainBuffer(false);
    },
    flush() {
      drainBuffer(true);
      if (buffer.length > 0) {
        processLine(buffer);
        buffer = "";
      }
      dispatch();
    },
  };
}

export async function consumeSseStream(response, onEvent) {
  if (!response.body) {
    const text = await response.text();
    const parser = createSseParser(onEvent);
    parser.feed(text);
    parser.flush();
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = createSseParser(onEvent);

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      if (value) {
        parser.feed(decoder.decode(value, { stream: true }));
      }
    }
    const tail = decoder.decode();
    if (tail) {
      parser.feed(tail);
    }
    parser.flush();
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // Ignore release errors when aborted.
    }
  }
}
