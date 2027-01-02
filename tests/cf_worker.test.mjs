import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const workerSource = fs.readFileSync(path.join(__dirname, "..", "cf_worker.js"), "utf8");
const workerUrl = "data:text/javascript;base64," + Buffer.from(workerSource, "utf8").toString("base64");
const { default: worker } = await import(workerUrl);

let updateSeq = 10000;

function jsonResponse(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function makePending(overrides = {}) {
  const options = overrides.options || [
    "酷态科10号",
    "酷态科 10号 Air 充电宝",
    "酷态科 10号 Plus 充电宝",
  ];
  return {
    type: "model_select",
    query: options[0],
    options,
    selected: [],
    ref_price: null,
    mode: "auto",
    expires_at: Math.floor(Date.now() / 1000) + 600,
    ...overrides,
    ...(overrides.options ? { query: overrides.query || options[0] } : {}),
  };
}

function makeState(pending = null) {
  const state = {
    items: [],
    notified: {},
    meta: { fetch_alert_at: "2026-12-31 09:00" },
  };
  if (pending) state.pending = pending;
  return state;
}

function createHarness({ state = makeState(), llmModels = [] } = {}) {
  const store = {
    state: JSON.parse(JSON.stringify(state)),
    sha: "sha-initial",
  };
  const calls = {
    sendMessage: [],
    answerCallback: [],
    editMarkup: [],
    editText: [],
    putWatchlist: [],
    llm: [],
    dispatches: [],
  };

  globalThis.fetch = async (url, options = {}) => {
    const u = String(url);
    const method = String(options.method || "GET").toUpperCase();
    let body = null;
    if (options.body) {
      try {
        body = JSON.parse(options.body);
      } catch {
        body = options.body;
      }
    }

    if (u.includes("api.telegram.org/botTOKEN/")) {
      const tgMethod = u.split("/").pop();
      if (tgMethod === "sendMessage") {
        calls.sendMessage.push(body);
        return jsonResponse({ ok: true, result: { message_id: 100 + calls.sendMessage.length } });
      }
      if (tgMethod === "answerCallbackQuery") {
        calls.answerCallback.push(body);
        return jsonResponse({ ok: true, result: true });
      }
      if (tgMethod === "editMessageReplyMarkup") {
        calls.editMarkup.push(body);
        return jsonResponse({ ok: true, result: { message_id: body.message_id } });
      }
      if (tgMethod === "editMessageText") {
        calls.editText.push(body);
        return jsonResponse({ ok: true, result: { message_id: body.message_id } });
      }
    }

    if (u.startsWith("https://api.github.com/repos/test/repo/contents/watchlist.json")) {
      if (method === "GET") {
        return jsonResponse({
          content: Buffer.from(JSON.stringify(store.state, null, 2), "utf8").toString("base64"),
          sha: store.sha,
        });
      }
      if (method === "PUT") {
        calls.putWatchlist.push(body);
        store.state = JSON.parse(Buffer.from(body.content, "base64").toString("utf8"));
        store.sha = "sha-" + (calls.putWatchlist.length + 1);
        return jsonResponse({ content: {}, sha: store.sha });
      }
    }

    if (u.includes("/actions/workflows/smzdm_monitor.yml/dispatches")) {
      calls.dispatches.push(body);
      return new Response(null, { status: 204 });
    }

    if (u.includes("api.deepseek.com/v1/tools/search")) {
      return jsonResponse({ results: [] });
    }

    if (
      u.includes("open.bigmodel.cn") ||
      u.includes("api.deepseek.com/chat") ||
      u.includes("api.siliconflow.cn")
    ) {
      calls.llm.push(body);
      const content = JSON.stringify({ models: llmModels });
      return jsonResponse({ choices: [{ message: { content } }] });
    }

    throw new Error(`Unexpected fetch: ${method} ${u}`);
  };

  const env = {
    TG_BOT_TOKEN: "TOKEN",
    TG_CHAT_ID: "12345",
    GITHUB_TOKEN: "gh-token",
    GITHUB_REPO: "test/repo",
    GITHUB_BRANCH: "main",
    GLM_API_KEY: "glm-key",
  };

  async function dispatch(update) {
    const waits = [];
    const ctx = {
      waitUntil(promise) {
        waits.push(Promise.resolve(promise));
      },
    };
    const req = new Request("https://worker.example.test/", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(update),
    });
    const resp = await worker.fetch(req, env, ctx);
    await Promise.all(waits);
    return resp;
  }

  function sendMessage(text) {
    return dispatch({
      update_id: ++updateSeq,
      message: { chat: { id: "12345" }, text },
    });
  }

  function sendCallback(data, { messageId = 42, cbId = "cb-query" } = {}) {
    return dispatch({
      update_id: ++updateSeq,
      callback_query: {
        id: cbId,
        from: { id: "12345" },
        message: { chat: { id: "12345" }, message_id: messageId },
        data,
      },
    });
  }

  return { store, calls, dispatch, sendMessage, sendCallback };
}

test("原词固定为第 1 项且候选中与原词相同时去重，超长按钮截断", async () => {
  const longQuery = "这是一个非常非常非常非常长的原始输入商品关键词测试超过三十个字符";
  const h = createHarness({
    state: makeState(),
    llmModels: [
      longQuery,
      "酷态科 10号 Air 充电宝",
      "酷态科 10号 Air 充电宝 黑色",
      "酷态科 10号 Ultra 充电宝 联名限定版配色",
    ],
  });
  await h.sendMessage(`/add ${longQuery}`);

  assert.equal(h.calls.putWatchlist.length, 1);
  assert.equal(h.calls.sendMessage.length, 1);
  const msg = h.calls.sendMessage[0];
  const keyboard = msg.reply_markup.inline_keyboard;
  assert.equal(keyboard[0][0].text.length <= 36, true);
  assert.match(keyboard[0][0].text, /^☐ 1\. /);
  assert.match(keyboard[0][0].text, /…$/);
  assert.equal(keyboard[0][0].callback_data, "sel:0");

  const pending = h.store.state.pending;
  assert.equal(pending.options[0], longQuery);
  assert.equal(pending.options.length, 3);
  assert.equal(pending.options[1], "酷态科 10号 Air 充电宝");
  assert.equal(pending.options[2], "酷态科 10号 Ultra 充电宝 联名限定版配色");
  assert.deepEqual(pending.selected, []);
  assert.equal(h.store.state.meta.fetch_alert_at, "2026-12-31 09:00");

  const rows = keyboard;
  assert.equal(rows.length, 4);
  assert.equal(rows[1][0].text, "☐ 2. 酷态科 10号 Air 充电宝");
  assert.equal(rows[1][0].callback_data, "sel:1");
  assert.equal(rows[2][0].text, "☐ 3. 酷态科 10号 Ultra 充电宝 联名限定版配色");
  assert.equal(rows[2][0].callback_data, "sel:2");
  assert.deepEqual(rows[rows.length - 1], [
    { text: "✅ 确认收录 (0)", callback_data: "sel:ok" },
    { text: "取消", callback_data: "sel:cancel" },
  ]);
});

test("候选与原词完全相同（含空格差异）时不重复列出", async () => {
  const h = createHarness({
    state: makeState(),
    llmModels: ["酷态科10号", "酷态科 10号", "酷态科 10号 Air 充电宝"],
  });
  await h.sendMessage("/add 酷态科10号");
  const pending = h.store.state.pending;
  assert.deepEqual(pending.options, ["酷态科10号", "酷态科 10号 Air 充电宝"]);
  const keyboard = h.calls.sendMessage[0].reply_markup.inline_keyboard;
  // 2 个选项 + 1 行底部操作
  assert.equal(keyboard.length, 3);
  assert.equal(keyboard[1][0].text, "☐ 2. 酷态科 10号 Air 充电宝");
});

test("LLM 型号识别 prompt 要求不要把配色/联名/礼盒拆成多候选", async () => {
  const h = createHarness({
    state: makeState(),
    llmModels: ["酷态科 10号 充电宝"],
  });
  await h.sendMessage("/add 酷态科10号");
  assert.equal(h.calls.llm.length, 1);
  const prompt = h.calls.llm[0].messages.map((m) => m.content).join("\n");
  assert.match(prompt, /不要仅因配色、联名版、限定版、礼盒版/);
  assert.match(prompt, /三体联名版/);
  assert.match(prompt, /65W vs 100W/);
  assert.match(prompt, /Air vs Pro/);
  assert.match(prompt, /颈椎按摩器 vs 按摩披肩/);
});

test("点击选项行切换 ☐/☑ 与「确认收录 (N)」计数", async () => {
  const pending = makePending();
  const h = createHarness({ state: makeState(pending) });

  await h.sendCallback("sel:1", { cbId: "cb-toggle-1" });
  assert.equal(h.calls.answerCallback.length, 1);
  assert.equal(h.calls.answerCallback[0].callback_query_id, "cb-toggle-1");
  assert.deepEqual(h.store.state.pending.selected, [1]);
  assert.equal(h.calls.editMarkup.length, 1);
  let kb = h.calls.editMarkup[0].reply_markup.inline_keyboard;
  assert.equal(kb[0][0].text, "☐ 1. 酷态科10号");
  assert.equal(kb[1][0].text, "☑ 2. 酷态科 10号 Air 充电宝");
  assert.equal(kb[2][0].text, "☐ 3. 酷态科 10号 Plus 充电宝");
  assert.equal(kb[3][0].text, "✅ 确认收录 (1)");
  assert.equal(h.calls.editMarkup[0].message_id, 42);

  await h.sendCallback("sel:1", { cbId: "cb-toggle-2" });
  assert.deepEqual(h.store.state.pending.selected, []);
  kb = h.calls.editMarkup[1].reply_markup.inline_keyboard;
  assert.equal(kb[1][0].text, "☐ 2. 酷态科 10号 Air 充电宝");
  assert.equal(kb[3][0].text, "✅ 确认收录 (0)");

  await h.sendCallback("sel:0", { cbId: "cb-toggle-3" });
  await h.sendCallback("sel:2", { cbId: "cb-toggle-4" });
  assert.deepEqual(h.store.state.pending.selected, [0, 2]);
  kb = h.calls.editMarkup[3].reply_markup.inline_keyboard;
  assert.equal(kb[0][0].text, "☑ 1. 酷态科10号");
  assert.equal(kb[2][0].text, "☑ 3. 酷态科 10号 Plus 充电宝");
  assert.equal(kb[3][0].text, "✅ 确认收录 (2)");
});

test("多选确认写入多个独立 [型号] 条目并保留 meta", async () => {
  const pending = makePending({ ref_price: 120, mode: "strict" });
  const h = createHarness({ state: makeState(pending) });

  await h.sendCallback("sel:0", { cbId: "cb-a" });
  await h.sendCallback("sel:2", { cbId: "cb-b" });
  await h.sendCallback("sel:ok", { cbId: "cb-ok", messageId: 42 });

  const state = h.store.state;
  assert.equal(state.pending, undefined);
  assert.equal(state.items.length, 2);
  assert.deepEqual(state.items.map((x) => x.name), ["酷态科10号", "酷态科 10号 Plus 充电宝"]);
  for (const item of state.items) {
    assert.equal(item.match_mode, "model");
    assert.equal(item.query, item.name);
    assert.equal(item.ref_price, 120);
    assert.equal(item.mode, "strict");
  }
  assert.deepEqual(state.meta, { fetch_alert_at: "2026-12-31 09:00" });

  assert.equal(h.calls.answerCallback.length, 3);
  assert.equal(h.calls.editText.length, 1);
  const edited = h.calls.editText[0];
  assert.equal(edited.message_id, 42);
  assert.match(edited.text, /1\. \[型号\] 酷态科10号/);
  assert.match(edited.text, /2\. \[型号\] 酷态科 10号 Plus 充电宝/);
  assert.deepEqual(edited.reply_markup, { inline_keyboard: [] });

  assert.equal(h.calls.dispatches.length, 2);
  assert.deepEqual(
    h.calls.dispatches.map((d) => d.inputs.check_item),
    ["酷态科10号", "酷态科 10号 Plus 充电宝"]
  );
});

test("多选确认对已存在监控项去重更新而不重复新增", async () => {
  const state = makeState(makePending({ selected: [0, 1] }));
  state.items = [
    {
      name: "酷态科10号",
      query: "酷态科10号",
      match_mode: "model",
      ref_price: 99,
      mode: "auto",
      added_at: "2026-12-30",
    },
  ];
  const h = createHarness({ state });
  await h.sendCallback("sel:ok", { cbId: "cb-ok" });
  assert.equal(h.store.state.items.length, 2);
  const existing = h.store.state.items.find((x) => x.name === "酷态科10号");
  assert.equal(existing.ref_price, 99);
  assert.ok(existing.updated_at);
  assert.equal(h.store.state.items.filter((x) => x.name === "酷态科10号").length, 1);
  assert.equal(h.store.state.meta.fetch_alert_at, "2026-12-31 09:00");
});

test("未勾选任何项点击确认时不写库并提示先勾选", async () => {
  const h = createHarness({ state: makeState(makePending()) });
  await h.sendCallback("sel:ok", { cbId: "cb-empty" });

  assert.equal(h.calls.putWatchlist.length, 0);
  assert.equal(h.store.state.items.length, 0);
  assert.ok(h.store.state.pending);
  assert.equal(h.calls.answerCallback.length, 1);
  assert.equal(h.calls.answerCallback[0].text, "请先至少勾选一项");
  assert.equal(h.calls.answerCallback[0].callback_query_id, "cb-empty");
  assert.equal(h.calls.editText.length, 0);
});

test("点击取消清除 pending、去掉按钮并提示已取消", async () => {
  const pending = makePending({ selected: [0] });
  const h = createHarness({ state: makeState(pending) });
  await h.sendCallback("sel:cancel", { cbId: "cb-cancel", messageId: 77 });

  assert.equal(h.store.state.pending, undefined);
  assert.equal(h.store.state.items.length, 0);
  assert.equal(h.store.state.meta.fetch_alert_at, "2026-12-31 09:00");
  assert.equal(h.calls.answerCallback.length, 1);
  assert.equal(h.calls.answerCallback[0].callback_query_id, "cb-cancel");
  assert.equal(h.calls.editText.length, 1);
  assert.equal(h.calls.editText[0].message_id, 77);
  assert.equal(h.calls.editText[0].text, "已取消。");
  assert.deepEqual(h.calls.editText[0].reply_markup, { inline_keyboard: [] });
});

test("callback 遇到过期 pending 时提示已过期并去掉原消息按钮", async () => {
  const pending = makePending({
    selected: [0],
    expires_at: Math.floor(Date.now() / 1000) - 5,
  });
  const h = createHarness({ state: makeState(pending) });
  await h.sendCallback("sel:0", { cbId: "cb-expired", messageId: 88 });

  assert.equal(h.calls.answerCallback.length, 1);
  assert.match(h.calls.answerCallback[0].text, /过期/);
  assert.equal(h.calls.editMarkup.length, 1);
  assert.deepEqual(h.calls.editMarkup[0].reply_markup, { inline_keyboard: [] });
  assert.equal(h.store.state.pending, undefined);
  assert.equal(h.store.state.items.length, 0);
});

test("pending 期间打字回复编号 1 收录原始输入词", async () => {
  const h = createHarness({ state: makeState(makePending()) });
  await h.sendMessage("1");

  assert.equal(h.store.state.pending, undefined);
  assert.equal(h.store.state.items.length, 1);
  assert.equal(h.store.state.items[0].name, "酷态科10号");
  assert.equal(h.store.state.items[0].match_mode, "model");
  assert.equal(h.store.state.meta.fetch_alert_at, "2026-12-31 09:00");
  assert.equal(h.calls.sendMessage.length, 1);
  assert.match(h.calls.sendMessage[0].text, /\[型号\] 酷态科10号/);
});

test("pending 期间打字回复多选编号 1 2 同时收录两项", async () => {
  const h = createHarness({ state: makeState(makePending()) });
  await h.sendMessage("1 2");

  assert.equal(h.store.state.pending, undefined);
  assert.deepEqual(
    h.store.state.items.map((x) => x.name),
    ["酷态科10号", "酷态科 10号 Air 充电宝"]
  );
  assert.equal(h.store.state.meta.fetch_alert_at, "2026-12-31 09:00");
  assert.equal(h.calls.dispatches.length, 2);
});

test("pending 期间逗号多选与全部选择均按按钮编号生效", async () => {
  const h1 = createHarness({ state: makeState(makePending()) });
  await h1.sendMessage("2,3");
  assert.deepEqual(
    h1.store.state.items.map((x) => x.name),
    ["酷态科 10号 Air 充电宝", "酷态科 10号 Plus 充电宝"]
  );

  const h2 = createHarness({ state: makeState(makePending()) });
  await h2.sendMessage("全部");
  assert.equal(h2.store.state.items.length, 3);
  assert.equal(h2.store.state.items[0].name, "酷态科10号");
});

test("pending 期间自然语言句子不误录入并保留 pending", async () => {
  const h = createHarness({ state: makeState(makePending()) });
  await h.sendMessage("这个型号只有一款，记住这个关键词就行");
  await h.sendMessage("这个型号只有一款记住这个关键词就行");
  await h.sendMessage("就买这个，谢谢");

  assert.equal(h.calls.putWatchlist.length, 0);
  assert.equal(h.store.state.items.length, 0);
  assert.ok(h.store.state.pending);
  assert.equal(h.store.state.meta.fetch_alert_at, "2026-12-31 09:00");
  assert.equal(h.calls.sendMessage.length, 3);
  for (const msg of h.calls.sendMessage) {
    assert.equal(msg.text, "请直接点击上方按钮勾选确认（或回复编号 / 「取消」）");
  }
});

test("pending 期间越界编号不写库并保留 pending", async () => {
  const h = createHarness({ state: makeState(makePending()) });
  await h.sendMessage("9");

  assert.equal(h.calls.putWatchlist.length, 0);
  assert.equal(h.store.state.items.length, 0);
  assert.ok(h.store.state.pending);
  assert.match(h.calls.sendMessage[0].text, /1-3/);
});
