import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const root = new URL("..", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");
const views = readFileSync(join(root, "src/controlViews.ts"), "utf8");
const css = readFileSync(join(root, "src/styles/control-center.css"), "utf8");

// ---------------------------------------------------------------------------
// 3.1: Artifacts workspace is a real grid driven by GET /api/artifacts —
// no more sampling only the first 10 chats.
// ---------------------------------------------------------------------------

const gridFn = views.match(/async function mountWorkspaceArtifacts\([\s\S]*?\n\}/);
assert.ok(gridFn, "mountWorkspaceArtifacts missing from controlViews");
const gridBody = gridFn[0];
const cardFn = views.match(/const artifactCard = \(a: any, chats: any\[\]\): string => \{[\s\S]*?\n\};/);
assert.ok(cardFn, "artifactCard missing from controlViews");
const cardBody = cardFn[0];

test("workspace no longer samples only the first 10 chats", () => {
  assert.ok(
    !views.includes("const sample = (chats || []).slice(0, 10);"),
    "old first-10-chats sampling still present",
  );
  assert.ok(
    !views.includes("request('/api/chats/' + encodeURIComponent(c.id) + '/artifacts')"),
    "old per-chat artifacts fan-out still present",
  );
  const branch = views.match(/if \(index === 7\) \{([\s\S]*?)\n    \}/);
  assert.ok(branch, "no index 7 branch in mountControlView");
  assert.ok(
    branch[1].includes("mountWorkspaceArtifacts(content, isCurrent)"),
    "index 7 does not mount the artifacts grid",
  );
});

test("grid is driven by GET /api/artifacts with q/format/sort/limit/offset", () => {
  assert.ok(gridBody.includes("request('/api/artifacts?' + params.toString())"));
  for (const key of ["limit", "offset", "sort", "q", "format"]) {
    assert.ok(gridBody.includes(key), `grid never sends ${key} to /api/artifacts`);
  }
  assert.ok(gridBody.includes("WORKSPACE_ARTIFACTS_PAGE_SIZE"));
});

test("toolbar has search box, format filter, and newest/oldest/name/size sort", () => {
  assert.ok(gridBody.includes('id="wsArtSearch"'), "search box missing");
  assert.ok(gridBody.includes('type="search"'), "search box is not type=search");
  assert.ok(gridBody.includes('id="wsArtFormat"'), "format filter missing");
  assert.ok(gridBody.includes("WORKSPACE_ARTIFACT_FORMATS"), "format options missing");
  assert.ok(gridBody.includes('id="wsArtSort"'), "sort select missing");
  for (const [value, label] of [["newest", "Newest first"], ["oldest", "Oldest first"], ["name", "Name A–Z"], ["size", "Largest first"]]) {
    assert.ok(views.includes(`['${value}', '${label}']`), `sort option ${value} missing`);
  }
  // Debounced typing + Enter both re-query; filter/sort changes reset to page 0.
  assert.ok(gridBody.includes("setTimeout(() => { st.q = search.value.trim(); st.page = 0; void load(); }, 300)"));
  assert.ok(gridBody.includes("event.key === 'Enter'"));
});

test("cards show created-at, size, chat/task label, version badge, status chip", () => {
  assert.ok(cardBody.includes("new Date(Number(a.created_at) * 1000).toLocaleString()"), "created-at missing");
  assert.ok(cardBody.includes("formatArtifactSize(a.file_size_bytes)"), "size missing");
  assert.ok(cardBody.includes("artifactChatLabel(a, chats)"), "chat label missing");
  assert.ok(cardBody.includes("task "), "task label missing");
  assert.ok(cardBody.includes("artifactVersionLabel(a)"), "version badge missing");
  assert.ok(views.includes("const artifactVersionLabel"), "version helper missing");
  assert.ok(cardBody.includes("artifactStatusLabel(a)"), "status chip missing");
  assert.ok(views.includes("const artifactStatusLabel"), "status helper missing");
  // 3.3 (deliberate change): the badge reads the real version
  // column now — the metadata/runs fallback moved server-side
  // (save_artifact folds metadata version / runs into the column),
  // so the label no longer consults metadata at all.
  const labelFn = views.match(/const artifactVersionLabel = \(a: any\): string =>\n  'v' \+ String\([^;]+\);/);
  assert.ok(labelFn, "artifactVersionLabel shape changed");
  assert.ok(labelFn[0].includes("a?.version"), "badge does not read the real version column");
  assert.ok(!labelFn[0].includes("metadata"), "badge still falls back to metadata instead of the real column");
});

test("cards have Preview, Download, and a menu (copy link / copy id / rename / delete)", () => {
  assert.ok(cardBody.includes("/preview"), "Preview action missing");
  assert.ok(cardBody.includes("/download"), "Download action missing");
  assert.ok(cardBody.includes('data-artifact-menu'), "card menu button missing");
  assert.ok(cardBody.includes("Copy download link"), "copy-link menu action missing");
  assert.ok(cardBody.includes("Copy artifact ID"), "copy-id menu action missing");
  // 3.3 (deliberate change — this test pinned the menu's lack of
  // rename/delete in 3.1): the menu now offers Rename and Delete,
  // wired to PATCH / DELETE /api/artifacts/{id} with a grid reload.
  assert.ok(cardBody.includes("Rename"), "rename menu action missing");
  assert.ok(cardBody.includes("data-rename-artifact"), "rename menu button missing");
  assert.ok(cardBody.includes("Delete"), "delete menu action missing");
  assert.ok(cardBody.includes("data-delete-artifact"), "delete menu button missing");
  assert.ok(gridBody.includes("data-rename-artifact"), "rename handler missing from grid");
  assert.ok(gridBody.includes("data-delete-artifact"), "delete handler missing from grid");
  assert.ok(gridBody.includes("jsonOptions('PATCH'"), "rename does not PATCH the artifact");
  assert.ok(gridBody.includes("{ method: 'DELETE' }"), "delete does not DELETE the artifact");
  assert.ok(gridBody.includes("window.prompt('New title'"), "rename does not prompt for a new title");
  assert.ok(gridBody.includes("window.confirm('Delete"), "delete does not confirm first");
});

test("grid state survives re-mounts and refresh only re-renders the grid", () => {
  assert.ok(views.includes("const workspaceArtifactsState = { q: '', format: '', sort: 'newest', page: 0 };"));
  assert.ok(gridBody.includes("value=\"' + safe(st.q) + '\""), "search text is not restored on mount");
  assert.ok(gridBody.includes("st.format === f ? ' selected' : ''"), "format is not restored on mount");
  assert.ok(gridBody.includes("st.sort === v ? ' selected' : ''"), "sort is not restored on mount");
  // load() rebuilds the grid + pager only — the toolbar (and the text
  // being typed in it) is built once per mount, outside load().
  const loadFn = gridBody.match(/const load = async \(\) => \{([\s\S]*?)\n  \};/);
  assert.ok(loadFn, "load() missing");
  assert.ok(loadFn[1].includes("grid.innerHTML"), "load() does not render the grid");
  assert.ok(!loadFn[1].includes("wsArtSearch"), "load() rebuilds the toolbar and would wipe typing");
});

test("pager shows range/total and disables at the ends", () => {
  assert.ok(gridBody.includes('id="wsArtPrev"') && gridBody.includes('id="wsArtNext"'));
  assert.ok(gridBody.includes("Showing ' + start + '–' + end + ' of ' + total"));
  assert.ok(gridBody.includes("prevBtn.disabled = st.page === 0;"));
  assert.ok(gridBody.includes("nextBtn.disabled = (st.page + 1) * WORKSPACE_ARTIFACTS_PAGE_SIZE >= total;"));
});

test("artifact grid CSS exists (3-column grid, collapsing on small screens)", () => {
  assert.ok(css.includes(".cc-artifact-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr))"));
  assert.ok(css.includes(".cc-artifact-card"));
  assert.ok(css.includes(".cc-artifact-toolbar"));
  assert.ok(css.includes(".cc-artifact-menu"));
  assert.ok(css.includes("@media(max-width:850px){.cc-artifact-grid{grid-template-columns:1fr}}"));
});

// ---------------------------------------------------------------------------
// 3.5 O6: in-app preview modal, versions view, per-format re-export.
// Search/filter/sort behaviour is unchanged (the 3.1 tests above
// still pin it); these tests pin only the new affordances.
// ---------------------------------------------------------------------------

test("preview opens an in-app modal instead of a new tab, per format", () => {
  assert.ok(!cardBody.includes("Preview ↗"), "card still links Preview to a new tab");
  assert.ok(cardBody.includes("data-preview-artifact"), "card Preview is not a modal button");
  assert.ok(cardBody.includes("data-preview-url"), "modal button carries no preview URL");
  assert.ok(views.includes("id=\"wsArtModal\""), "preview modal missing from workspace view");
  assert.ok(views.includes("role=\"dialog\""), "preview modal has no dialog role");
  assert.ok(views.includes("wsArtModalClose"), "preview modal has no close button");
  assert.ok(gridBody.includes("openPreview"), "grid never opens the preview modal");
  // PDF renders in an iframe, text formats are fetched and escaped,
  // images use <img>; office/html get the download fallback, never
  // an in-app render.
  assert.ok(views.includes("'<iframe src=\"' + safe(previewUrl)"), "PDF preview is not an iframe");
  assert.ok(views.includes("PREVIEWABLE_TEXT_FORMATS"), "text preview allow-list missing");
  assert.ok(views.includes("'<pre>' + safe(await res.text())"), "text preview is not fetched + escaped");
  assert.ok(views.includes("PREVIEWABLE_IMAGE_FORMATS"), "image preview allow-list missing");
  assert.ok(views.includes("No in-app preview for ."), "no-preview fallback missing");
  assert.ok(views.includes("apiFetch(API + '/api/artifacts/' + encodeURIComponent(a.artifact_id) + '/preview')"), "text preview does not use the authed preview fetch");
});

test("versions view lists the artifact's version history with status", () => {
  assert.ok(cardBody.includes("data-versions-artifact"), "card has no Versions button");
  assert.ok(cardBody.includes("cc-artifact-versions-wrap"), "card has no versions container");
  assert.ok(gridBody.includes("'/versions'"), "grid never fetches the versions endpoint");
  assert.ok(gridBody.includes("cc-artifact-versions"), "versions list markup missing");
  assert.ok(gridBody.includes("artifactVersionLabel(v)"), "versions list shows no version badge");
  assert.ok(gridBody.includes("artifactStatusLabel(v)"), "versions list shows no status chip");
  // Superseded rows stay visible: the list renders every returned
  // version, and toggling hides it again without refetching.
  assert.ok(gridBody.includes("wrap.dataset.loaded"), "versions list refetches on every toggle");
});

test("per-format re-export offers the other supported formats from the card", () => {
  assert.ok(views.includes("const REEXPORT_FORMATS"), "re-export format list missing");
  for (const f of ["pdf", "docx", "pptx", "xlsx", "csv", "markdown", "html", "txt"]) {
    assert.ok(views.includes(`['${f}',`), `re-export does not offer ${f}`);
  }
  assert.ok(cardBody.includes("data-reexport-artifact"), "card has no re-export control");
  assert.ok(cardBody.includes("Re-export as"), "re-export control is unlabeled");
  assert.ok(cardBody.includes("REEXPORT_FORMATS.filter(([f]) => f !== ownFmt)"), "re-export still offers the card's own format");
  assert.ok(gridBody.includes("'/re-export'"), "grid never calls the re-export endpoint");
  assert.ok(gridBody.includes("jsonOptions('POST', { format: fmt })"), "re-export does not POST the chosen format");
});

test("preview modal and versions CSS exists", () => {
  assert.ok(css.includes(".cc-artifact-modal{position:fixed;inset:0"));
  assert.ok(css.includes(".cc-artifact-modal-dialog"));
  assert.ok(css.includes(".cc-artifact-modal-body iframe"));
  assert.ok(css.includes(".cc-artifact-versions{list-style:none"));
});
