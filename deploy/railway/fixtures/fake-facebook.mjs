// A stand-in for the parts of Facebook that workspace/lib/facebook_groups.mjs
// touches: the joined-groups page, a group composer with a slow image upload,
// a group that holds posts for approval, one with no post box, and one that
// sends the account to a security check. GET /posts lists what was posted.
import { createServer } from "node:http";

export function fakeFacebook() {
const posts = [];
const composer = (pending) => `
<button>Joined</button>
<div role="button" tabindex="0" id="open">Write something...</div>
<script>
document.getElementById("open").onclick = () => {
  const d = document.createElement("div");
  d.setAttribute("role", "dialog"); d.setAttribute("aria-label", "Create post");
  d.innerHTML = '<div role="textbox" contenteditable="true" style="min-height:40px;border:1px solid #ccc"></div>' +
    '<div role="button" aria-label="Photo/video" tabindex="0" id="pv">Photo/video</div>' +
    '<div role="button" aria-label="Post" aria-disabled="true" tabindex="0" id="post">Post</div>';
  document.body.appendChild(d);
  const box = d.querySelector('[role=textbox]'), btn = d.querySelector('#post');
  box.addEventListener('input', () => btn.setAttribute('aria-disabled', box.innerText.trim() ? 'false' : 'true'));
  d.querySelector('#pv').onclick = () => { const i = document.createElement('input'); i.type='file'; i.multiple=true; i.style.display='none'; d.appendChild(i);
    i.addEventListener('change', () => {
      const bar = document.createElement('div'); bar.setAttribute('role','progressbar'); bar.setAttribute('aria-label','Upload progress'); bar.textContent='uploading'; d.appendChild(bar);
      setTimeout(() => { bar.remove(); for (const f of i.files) { const img = document.createElement('img'); img.src = URL.createObjectURL(f); img.style.height='200px'; d.appendChild(img); } }, 1500);
    }); };
  btn.onclick = async () => {
    if (btn.getAttribute('aria-disabled') === 'true') return;
    const i = d.querySelector('input[type=file]');
    const files = i ? [...i.files].map(f => f.name + ':' + f.size) : [];
    await fetch('/record', { method: 'POST', body: JSON.stringify({ group: location.pathname, text: box.innerText, files }) });
    d.remove();
    ${pending ? `document.body.insertAdjacentHTML('beforeend', '<p>Your post is pending admin approval.</p>');` : ""}
  };
};
</script>`;
return createServer(async (req, res) => {
  const url = new URL(req.url, "http://x");
  let body = ""; for await (const c of req) body += c;
  if (url.pathname === "/record") { posts.push(JSON.parse(body)); res.end("ok"); return; }
  if (url.pathname === "/posts") { res.end(JSON.stringify(posts)); return; }
  if (url.pathname === "/groups/222/") { res.writeHead(302, { location: "/checkpoint/123/" }); res.end(); return; }
  const html = (b) => { res.writeHead(200, { "content-type": "text/html", "set-cookie": url.pathname.startsWith("/login") || url.pathname.startsWith("/checkpoint") ? [] : ["c_user=4242; Path=/; Max-Age=31536000"] }); res.end(`<!doctype html><html><body>${b}</body></html>`); };
  if (url.pathname === "/login") return html(`<p>Log in</p><script>setTimeout(() => { document.cookie = "c_user=4242; path=/; max-age=31536000"; location.href = "/"; }, 1500)</script>`);
  if (url.pathname.startsWith("/checkpoint")) return html("<p>Security check</p>");
  if (url.pathname === "/groups/joins/") return html(`
    <a href="/groups/feed/">Your feed</a><a href="/groups/discover/">Discover</a>
    <a href="/groups/111/">Harare Deals</a><a href="/groups/111/">View group</a>
    <a href="/groups/harare.cars/?ref=x">Harare Cars &amp; Parts</a>
    <a href="/groups/333/">Bulawayo Market</a><a href="/groups/444/">Announcements Only</a>`);
  if (url.pathname === "/groups/111/" || url.pathname === "/groups/harare.cars/") return html(`<h1>Group</h1>${composer(false)}`);
  if (url.pathname === "/groups/333/") return html(`<h1>Group</h1>${composer(true)}`);
  if (url.pathname === "/groups/444/") return html(`<h1>Group without posting</h1>`);
  return html("<p>Home</p>");
});
}
