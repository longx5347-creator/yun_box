import re

# 结尾说明标签：mm=云盘(R2)，mn=私密聊天群。
# 标签须位于末尾、前面为行首或空白，避免误伤 URL/单词里的 "mm"。
TAG_RE = re.compile(r"(?:^|\s)(mm|mn)\s*$", re.IGNORECASE)

TARGET_CLOUD = "cloud"      # mm -> Cloudflare R2
TARGET_PRIVATE = "private"  # mn -> 私密聊天群


def parse_tag(text: str | None):
    """返回 (target, clean_text)。

    target ∈ TARGET_CLOUD / TARGET_PRIVATE / None；clean_text 为去掉标签后的正文。
    """
    if not text:
        return None, text or ""
    m = TAG_RE.search(text)
    if not m:
        return None, text
    tag = m.group(1).lower()
    clean = text[: m.start()].rstrip()
    return (TARGET_CLOUD if tag == "mm" else TARGET_PRIVATE), clean
