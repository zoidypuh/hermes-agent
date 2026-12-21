"""Canonical xAI performance markup for spoken replies.

Kept identical in Hermes (speech/synthesis/xai_tags.py) and the standalone
Relay (relay/xai_tags.py). Neither runtime requires the other to be installed.
"""
import re

WRAPPERS = (
    "soft", "whisper", "loud", "emphasis", "slow", "fast", "higher-pitch",
    "lower-pitch", "build-intensity", "decrease-intensity", "sing-song",
    "singing", "laugh-speak", "happy", "sad", "angry", "excited", "calm",
    "surprised", "sympathetic", "curious", "sarcastic", "confident", "playful", "nervous",
)
# These are distinct performances, including the catalog's spelling variants.
EFFECTS = frozenset("""
    laugh chuckle giggle kiss sigh breath cry hum-tune laughing laughs chuckleing
    chortle chortleing cackle cackleing giggleing giggling guffaw guffawing snicker
    soft-laugh nervous-laugh evil-laugh crying sob sobbing sobing whimper whimpering
    squeal squealing shriek shrieking disgusted breathing deep-breath heavy-breathing
    inhaleing gasps pant panting sighing wheeze wheezeing yawn yawning yawns snore
    snoreing hum huming whistle shush shushing clear-throat clears-throat throat-clear
    cough coughing coughs hiccuping hiccups sneeze sneezeing sneezes sniffle sniffleing
    snort chokeing gag gaging retch retching groan groaning grunt grunting grunts
    raspberry raspberrying spit teeth-chatter moan moaning hiss hissing howling inhale
    exhale pause long-pause tsk tongue-click lip-smack wail breatheing exhaleing gasp
    gasping whistles hiccup sniff croak belching sucking purr purring meowing howl
    choke belch
""".split()) | {"clear throat", "clearing throat", "clears throat"}

# Skip Markdown examples, escaped markup, wiki links and link labels. Match
# whole names so a wrapper like soft can never consume the effect soft-laugh.
_TOKEN = re.compile(
    r"(?P<code>(?<![`~])(?P<fence>`+|~{3,})(?![`~]).*?(?P=fence)(?![`~]))"
    r"|(?<![\\\[])(?:(?P<square>\[)|<)[ \t]*(?P<close>/?)[ \t]*"
    r"(?P<name>[a-z][a-z-]*(?: [a-z]+)?)[ \t]*(?P<empty>/?)[ \t]*"
    r"(?(square)\](?!\(|:[ \t])|>)",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)


def normalize_xai_tags(text: str, *, partial: bool = False) -> str:
    """Keep the words verbatim. Defer incomplete previews, drop only stray
    control tags at finalization, and keep the outer style if styles nest.
    """
    if "[" not in text and "<" not in text:
        return text
    pieces = []
    stack = []
    cursor = 0
    for token in _TOKEN.finditer(text):
        if token["code"]:
            continue
        name = token["name"].lower()
        if name not in EFFECTS and name not in WRAPPERS:
            continue
        pieces.append(text[cursor:token.start()])
        cursor = token.end()
        if name in EFFECTS:
            if not token["close"]:
                pieces.append(f"[{name}]")
        elif token["close"]:
            if stack and stack[-1][0] == name:
                _, index, start = stack.pop()
                if not stack and text[start:token.start()].strip():
                    pieces[index] = f"<{name}>"
                    pieces.append(f"</{name}>")
        elif not token["empty"]:
            # Fill the opening token only after seeing the matching close.
            stack.append((name, len(pieces), cursor))
            pieces.append("")
    if partial and (stack or re.search(r"[\[<][ \t/a-z-]*\Z", text, re.IGNORECASE)):
        return ""
    pieces.append(text[cursor:])
    return "".join(pieces)
