/* Virtual RM web chat widget: a chat button for any website that opens the Virtual RM's chat in a panel.

   <script src="https://<virtual-rm-host>/widget.js" async></script>

   Optional attributes on the script tag:
     data-token="<link token>"   open this customer's application (a logged-in portal); without it, a new chat
     data-label="Talk to your RM" the button's words                (default: Chat with us)
     data-position="left"         the corner                        (default: right)
     data-open="true"             open the panel when the page loads
   From the page: VirtualRM.open(), VirtualRM.close(), VirtualRM.toggle().

   The chat runs in an iframe from the Virtual RM's own address, so the site's styles cannot touch it and the
   site cannot read it. The Virtual RM only lets the sites listed in WIDGET_ORIGINS show it in a frame. */
(function () {
  "use strict";
  if (window.VirtualRM) return;
  var script = document.currentScript;
  if (!script) return;
  var base = new URL(script.src, location.href).origin;
  var token = script.getAttribute("data-token") || "";
  var label = script.getAttribute("data-label") || "Chat with us";
  var left = script.getAttribute("data-position") === "left";

  var css =
    ":host{all:initial}" +
    "*{box-sizing:border-box;font-family:Inter,system-ui,-apple-system,'Segoe UI',Roboto,sans-serif}" +
    ".launch{position:fixed;bottom:24px;" + (left ? "left" : "right") + ":24px;z-index:2147483000;display:flex;" +
    "align-items:center;gap:8px;height:52px;padding:0 20px 0 16px;border:0;border-radius:26px;cursor:pointer;" +
    "background:#0b1f33;color:#fff;font-size:15px;font-weight:800;box-shadow:0 16px 34px rgba(11,31,51,.24)}" +
    ".launch:hover{background:#0f3152}.launch:focus-visible,.close:focus-visible{outline:3px solid #67e8f9;outline-offset:2px}" +
    ".launch svg{color:#5eead4}" +
    ".launch svg{width:22px;height:22px;flex:none}" +
    ".dot{position:absolute;top:6px;" + (left ? "left" : "right") + ":8px;width:12px;height:12px;border-radius:50%;" +
    "background:#ef4444;border:2px solid #fff}" +
    ".dot[hidden]{display:none}" +
    ".panel{position:fixed;bottom:88px;" + (left ? "left" : "right") + ":24px;z-index:2147483000;width:400px;" +
    "height:min(640px,calc(100vh - 112px));display:flex;flex-direction:column;border-radius:22px;overflow:hidden;" +
    "background:#fff;box-shadow:0 22px 70px rgba(15,32,51,.22);border:1px solid #e3eaf0}" +
    ".panel[hidden]{display:none}" +
    ".bar{display:flex;justify-content:flex-end;align-items:center;height:40px;padding:0 8px;" +
    "background:linear-gradient(135deg,#0b1f33,#0f3152)}" +
    ".close{border:0;background:transparent;color:#fff;font-size:13px;font-weight:700;cursor:pointer;padding:6px 12px;" +
    "border-radius:999px}.close:hover{background:rgba(255,255,255,.14)}" +
    "iframe{flex:1;width:100%;border:0;background:#fff}" +
    "@media (max-width:520px){.panel{inset:0;width:auto;height:auto;bottom:0;border-radius:0;border:0}" +
    ".launch .words{display:none}.launch{padding:0 15px}}" +
    "@media (prefers-color-scheme:dark){.panel,iframe{background:#071624}.panel{border-color:#1b3550}}";

  var host = document.createElement("div");
  host.setAttribute("data-virtual-rm", "");
  var root = host.attachShadow ? host.attachShadow({ mode: "open" }) : host;
  root.innerHTML =
    "<style>" + css + "</style>" +
    "<div class='panel' id='panel' role='dialog' aria-label='Chat with your relationship manager' hidden>" +
    "<div class='bar'><button class='close' type='button' aria-label='Close the chat'>Close ✕</button></div></div>" +
    "<button class='launch' type='button' aria-expanded='false' aria-controls='panel'>" +
    "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' " +
    "stroke-linejoin='round' aria-hidden='true'><path d='M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z'/></svg>" +
    "<span class='words'></span><span class='dot' hidden></span></button>";
  var panel = root.querySelector(".panel"), button = root.querySelector(".launch");
  var dot = root.querySelector(".dot"), frame = null, isOpen = false;
  root.querySelector(".words").textContent = label;   // set as text: a label never becomes markup
  button.setAttribute("aria-label", label);

  function src() {
    return base + "/chat?embed=1" + (token ? "&t=" + encodeURIComponent(token) : "");
  }
  function open() {
    if (!frame) {  // the chat (and its session) starts only when the customer opens it
      frame = document.createElement("iframe");
      frame.title = "Chat with your relationship manager";
      frame.allow = "microphone; autoplay";  // voice notes, voice mode and spoken replies
      frame.src = src();
      panel.appendChild(frame);
    }
    panel.hidden = false; isOpen = true; dot.hidden = true;
    button.setAttribute("aria-expanded", "true");
  }
  function close() {
    panel.hidden = true; isOpen = false;
    button.setAttribute("aria-expanded", "false");
    button.focus();
  }
  function toggle() { if (isOpen) close(); else open(); }

  button.addEventListener("click", toggle);
  root.querySelector(".close").addEventListener("click", close);
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && isOpen) close(); });
  window.addEventListener("message", function (e) {  // a new reply while the panel is closed: show a dot
    if (e.origin !== base || !e.data || e.data.type !== "vrm-chat") return;
    if (e.data.event === "message" && !isOpen) dot.hidden = false;
  });

  function mount() {
    document.body.appendChild(host);
    if (script.getAttribute("data-open") === "true") open();
  }
  if (document.body) mount(); else document.addEventListener("DOMContentLoaded", mount);
  window.VirtualRM = { open: open, close: close, toggle: toggle };
})();
