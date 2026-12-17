/* 登录页：密码 + TOTP 双因素。成功后回到 next 指定页面（默认浏览页）。 */

function targetAfterLogin(){
  const next = new URLSearchParams(location.search).get("next") || "";
  // 只接受本站相对路径，避免开放重定向
  if(next && next.startsWith("/") && !next.startsWith("//")) return next;
  return "/viewer.html";
}

function showError(msg){
  const el = $("loginErr");
  el.textContent = msg || "";
  el.classList.toggle("show", !!msg);
}

$("loginForm").addEventListener("submit", async ev => {
  ev.preventDefault();
  const btn = $("btnLogin");
  const payload = {
    username: $("username").value.trim(),
    password: $("password").value,
    code: $("code").value.trim(),
  };
  if(!payload.username || !payload.password || !payload.code){
    showError("请填写用户名、密码与动态验证码");
    return;
  }
  btn.disabled = true; btn.textContent = "登录中…";
  showError("");
  try {
    const r = await fetch("/api/auth/login", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if(!d.ok){ showError(d.error || "登录失败"); return; }
    location.replace(targetAfterLogin());
  } catch(e){
    showError("网络异常，请重试");
  } finally {
    btn.disabled = false; btn.textContent = "登录";
  }
});

/* 已登录直接进站，不必重复输入 */
(async () => {
  try {
    const r = await fetch("/api/auth/session");
    const d = await r.json();
    if(d.authenticated) location.replace(targetAfterLogin());
  } catch(e){}
})();
