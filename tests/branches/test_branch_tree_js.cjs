"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// A small DOM boundary runs the real UI module with controlled API responses.
function page({missing = false, unavailable = false, transport = null, loseReply = false} = {}) {
  const elements = [], observers = [], requests = [], messages = [], listeners = new Map();
  class Element {
    constructor(tag = "div") {
      this.tagName = tag; this.children = []; this.textContent = "";
      this.classList = {add() {}, toggle() {}};
      elements.push(this);
    }
    get textContent() {return this._text || "";}
    set textContent(value) {this._text = value; if (this.id === "delete-message") messages.push(value);}
    append(...items) {this.children.push(...items);}
    replaceChildren(...items) {this.children = items; this.textContent = "";}
    addEventListener(type, callback) {this[type] = callback;}
    setAttribute() {}
    removeAttribute() {}
    showModal() {this.open = true;}
    close() {this.open = false;}
    scrollIntoView() {}
  }
  const ids = new Map();
  for (const id of ["branch-tree", "tree-status", "tree-operation", "detail", "crumbs",
      "error", "notice", "tree-refresh", "tree-collapse", "query-add", "delete-dialog",
      "delete-summary", "delete-nodes", "keep-nodes", "keep-ancestors", "delete-message",
      "delete-confirm", "delete-reload", "delete-cancel"]) {
    const element = new Element(); element.id = id; ids.set(id, element);
  }
  const heading = new Element("h2"); heading.textContent = "vpn";
  const actions = new Element();
  ids.get("detail").append(heading, actions);
  const document = {
    getElementById: id => elements.find(element => element.id === id) || null,
    createElement: tag => new Element(tag),
    querySelector: selector => selector === "#detail h2" ? heading : selector === "#detail .actions" ? actions : null,
  };
  const location = {hash: "#vpn", pathname: "/", search: ""};
  const window = {
    addEventListener: (type, callback) => {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(callback);
    },
    dispatchEvent: event => {for (const callback of listeners.get(event.type) || []) callback(event);},
  };
  const state = {missing, unavailable, posts: 0, polls: 0};
  const node = {term: "live root", children: 0, parents: 0, reachable: true};
  const context = {
    document, location, window, URLSearchParams, console,
    crypto: require('node:crypto'),
    setTimeout: callback => setTimeout(callback,5), clearTimeout,
    setInterval: () => 0, // the 15 s working-mark refresh (#34) never fires in these tests
    history: {replaceState: () => {location.hash = "";}},
    Event: class {constructor(type) {this.type = type;}},
    MutationObserver: class {constructor(callback) {this.callback = callback;}
      observe(target) {observers.push({target, callback: this.callback});}},
    fetch: async (url, options) => {
      requests.push(url);
      if (url === '/api/delete') state.posts++;
      if (transport) return transport(url,options);
      const response = value => ({ok:true,status:200,json:async()=>value});
      if (url === '/api/delete') {
        if (loseReply) throw Error('Lost POST response');
        return new Promise(resolve => {state.finishPost = () => resolve(response({removed:['vpn'],preserved:[]}));});
      }
      if (url.startsWith('/api/delete-status?')) {
        state.polls++;
        if (state.polls < 3) return response({request_id:'test',term:'vpn',state:'waiting',elapsed:state.polls});
        state.missing = true;
        state.finishPost?.();
        return response({term:'vpn',state:'completed',removed_count:1,preserved_count:0});
      }
      const focused = url.includes("focus=vpn") || url.includes("delete-plan?");
      const status = state.unavailable ? 503 : focused && state.missing ? 404 : 200;
      return {ok: status === 200, status, json: async () => status === 200
        ? url.includes('delete-plan?')
          ? {term:'vpn',remove:['vpn'],preserved:[],ancestors:[],counts:{},fingerprint:'fixture'}
          : {nodes: [node], path: [], operation: null, updated: 1}
        : {error: status === 404 ? "Узел не найден" : "База временно недоступна"}};
    },
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "..", "trends", "panel", "static", "branch_tree.js"), "utf8"), context);
  return {ids, document, location, state, requests, observers, messages};
}
const settle = async () => {for (let i = 0; i < 12; i++) await new Promise(resolve => setImmediate(resolve));};
const treeTerms = page => page.ids.get("branch-tree").children[0]?.children.length || 0;
async function eventually(check) {
  for(let i=0;i<400;i++) {if(check())return;await new Promise(resolve=>setTimeout(resolve,5));}
  assert.ok(check(),'UI did not finish automatically');
}

test("a deleted selected query returns to current roots and clears stale details", async () => {
  const view = page({missing: true});
  await settle();
  assert.equal(view.location.hash, "");
  assert.equal(treeTerms(view), 1);
  assert.match(view.ids.get("detail").children.map(node => node.textContent).join(" "), /удалён/);
  assert.equal(view.ids.get("error").textContent, "");
});

test("a temporary API failure never masquerades as deletion", async () => {
  const view = page({unavailable: true});
  await settle();
  assert.equal(view.location.hash, "#vpn");
  assert.match(view.ids.get("tree-status").textContent, /недоступна/);
  assert.equal(view.requests.length, 1);
});

test("the existing detail refresh signal recovers a node deleted in another view", async () => {
  const view = page();
  await settle();
  view.state.missing = true;
  view.ids.get("error").textContent = "Узел не найден";
  for (const observer of view.observers) if (observer.target === view.ids.get("error")) observer.callback();
  await settle();
  assert.equal(view.location.hash, "");
  assert.equal(treeTerms(view), 1);
});

test("opening an already deleted branch cannot leave a stale delete preview", async () => {
  const view = page();
  await settle();
  view.state.missing = true;
  await view.document.getElementById("delete-open").onclick();
  await settle();
  assert.equal(view.location.hash, "");
  assert.equal(view.ids.get("delete-dialog").open, false);
  assert.equal(view.ids.get("delete-confirm").disabled, true);
});

for (const loseReply of [false,true]) test(`confirm completes automatically, lost POST reply=${loseReply}`, async () => {
  const view = page({loseReply});
  await settle();
  await view.document.getElementById('delete-open').onclick();
  assert.equal(view.ids.get('delete-dialog').open,true);
  const sent = view.ids.get('delete-confirm').onclick();
  await eventually(()=>view.ids.get('notice').textContent.includes('Безвозвратно удалено'));
  await sent;
  assert.equal(view.state.posts,1,'must never retry a destructive POST');
  assert.equal(view.ids.get('delete-dialog').open,false);
  assert.equal(view.location.hash,'');
  assert.ok(view.messages.some(value=>value.includes('1 с.')),'waiting progress is visible');
});

test('real HTTP confirm waits for worker then recovers a deliberately lost POST reply',
  {skip: !process.env.TRENDS_UI_TEST_ORIGIN}, async () => {
    const origin = process.env.TRENDS_UI_TEST_ORIGIN;
    const view = page({transport:async(url,options)=>{
      const request = fetch(origin+url,{...options,headers:{Origin:origin,...options?.headers}});
      if(url==='/api/delete') {
        // Let the server finish the accepted request; discard its response only.
        request.catch(()=>{});
        throw Error('Simulated connection loss after sending confirm');
      }
      return request;
    }});
    await eventually(()=>view.document.getElementById('delete-open'));
    await view.document.getElementById('delete-open').onclick();
    await view.ids.get('delete-confirm').onclick();
    await eventually(()=>view.ids.get('notice').textContent.includes('Безвозвратно удалено'));
    assert.equal(view.state.posts,1);
    assert.equal(view.ids.get('delete-dialog').open,false);
    assert.equal(view.location.hash,'');
    assert.match(view.ids.get('notice').textContent,/узлов: 4/);
    assert.ok(view.messages.some(value=>value.includes('с. Затем узлы удалятся')));
  });
