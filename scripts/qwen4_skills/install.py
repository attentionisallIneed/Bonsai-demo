"""Build the private catalog and the optional overlay for the bundled Llama Chat UI."""
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
LIBRARY = ROOT / ".chat-skills"
UI = ROOT / "bin" / "qwen4-chat-ui"


def publish(path, content):
    if path.exists() and path.read_bytes() == content:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(content)
    Path(tmp.name).replace(path)


def catalog(folder):
    skills = []
    for source in sorted(folder.glob("*.md")):
        # The file stem is a stable ID. Never evaluate Markdown or YAML.
        name = source.stem
        if not re.fullmatch(r"[\w.-]{1,64}", name) or source.is_symlink():
            raise ValueError(f"Invalid skill filename: {source.name}")
        prompt = source.read_text(encoding="utf-8-sig").strip()
        if not prompt or "【/Skill】" in prompt or "【Skill · " in prompt:
            raise ValueError(f"Empty skill or reserved delimiter in {source.name}")
        heading = re.search(r"^#\s+(.+)$", prompt, re.MULTILINE)
        title = heading[1].strip()[:64] if heading else name
        skills.append(dict(name=name, title=title, prompt=prompt))
    return json.dumps(skills, ensure_ascii=False).encode("utf-8")


def install(ui=UI, library=LIBRARY):
    library.mkdir(exist_ok=True)
    private = catalog(library)
    module_url = "_app/immutable/chunks/BZ5WM00a.js"
    module = (ui / module_url).read_text(encoding="utf-8")
    if "async saveSystemPrompt(" not in module or "q_e as dn" not in module:
        raise ValueError("Expected Llama Chat b13098. Check the store adapter before upgrading.")
    js = (HERE / "skill-picker.js").read_bytes()
    css = (HERE / "skill-picker.css").read_bytes()
    version = sha256(js + css).hexdigest()[:12]
    # Keep upstream assets unchanged. Only the shell and worker need overlays.
    index = (ui / "index.html").read_text(encoding="utf-8")
    start = "kit.start(app, element);"
    if index.count("</head>") != 1 or index.count(start) != 1:
        raise ValueError("Unexpected Llama Chat shell version")
    # Set the native registration path after kit.init and before the layout mounts.
    # Keep it stable across picker updates so each release doesn't reinstall a PWA.
    configure = (HERE / "worker-init.js").read_text(encoding="utf-8")
    index = index.replace(start, configure.replace("__CHAT_MODULE__", module_url) + "\n" + start)
    tags = (f'<link rel="stylesheet" href="/skill-picker.css?v={version}">\n'
            f'<script type="module" src="/skill-picker.js?v={version}"></script>\n')
    publish(library / "catalog.json", private)
    publish(ui / "skill-picker.css", css)
    publish(ui / "skill-picker.js", js)
    publish(ui / "skills-chat.html", index.replace("</head>", tags + "</head>").encode())
    publish(ui / "skills-worker.js", (HERE / "chat-worker.js").read_bytes())
    print(f"Chat skills {version} installed. Private catalog contains {len(json.loads(private))} skill(s).")


if __name__ == "__main__":
    install()
