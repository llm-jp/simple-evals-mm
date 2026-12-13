# SPDX-License-Identifier: Apache-2.0
"""How a decoded grounding document is packaged onto an OpenAI chat response, and how groundings
in a request become the prompt text the model was trained on.

Free of torch, vLLM and vllm-omni imports: everything here is string and dict shuffling, so it can
be tested without a GPU or an engine. The hooks that call it live in `model.py`; the decoding
itself is in `document.py`.
"""

import json
import re

#: `vllm_xargs: {"grounding": <mode>}`. Setting nothing returns the text with each grounding in
#: extended tokens, and no `grounding` field.
#: * `json_objects` -- `content` is the document `document.decode_text` builds: the text with each
#:   grounding named `<points id="N">label</points>`, and the elements under `multi_modal`.
#: * `grounding_tokens` -- `content` is the extended-token text, and the same elements ride as
#:   `message.grounding`.
GROUNDING_MODES = ("json_objects", "grounding_tokens")
TOKEN_MODES = ("grounding_tokens",)

#: The modes whose `content` is a document this server builds rather than the model's own text.
#: `response_format` is dropped for these -- see `strip_response_format`.
DOCUMENT_MODES = ("json_objects",)


def resolve_grounding_mode(value):
    """A requested mode, or None when nothing was asked for. Raises on anything else."""
    if value is None:
        return None
    if value not in GROUNDING_MODES:
        raise ValueError(
            f"unknown grounding mode {value!r}; expected one of {', '.join(GROUNDING_MODES)}")
    return value

DATA_PREFIX = "data: "
DONE_PREFIX = "data: [DONE]"

PLACEHOLDER = "<|PLACEHOLDER|>"

# The tag kinds `Molmo3GroundingPreprocessor.extract_grounding` knows how to decode. Kept as literal
# openers rather than a regex because the streaming machine has to answer "could this still become a
# tag?" about a half-arrived string, which a match either way cannot say.
GROUNDING_TAG_KINDS = ("points3d", "pointsn", "points", "tracks", "bboxes", "seg", "box3d",
                       "dopoints")
TAG_OPENERS = tuple(f'<{kind} coords="' for kind in GROUNDING_TAG_KINDS)






def _walk_extended(token_ids, triples, mask_anchors, config, complete=True) -> tuple:
    """`token_ids` with every grounding token replaced by one that names what it selected.

    Three shapes, all keyed off what FOLLOWS a patch token rather than off counting patch tokens.
    `constrain` makes that exact: after a patch token it masks the sampler to grounding ids only,
    and after an end-of-points patch it masks grounding ids *out*. So "is the next token a grounding
    token" is a guarantee, not a heuristic -- which matters because `end_of_points` never reaches
    the payload (it is consumed by `constrain` in the same forward).

      * `<|POINT_PATCH|><|POINT_SUBPATCH|><|POINT_LOC|>` -> `<|PATCH_n|><|SUBPATCH_s|><|LOC_l|>`,
        from the triple recorded at the `<|POINT_LOC|>` step. The k-th location token owns the k-th
        triple.
      * `<|POINT_PATCH|><|SEG_MASK|>` -> `<|PATCH_anchor|><|MASK|>`, from `mask_anchors` -- the
        patch the preceding patch token chose, which is the only record of which image a mask
        belongs to.
      * a patch token followed by no grounding token -> `<|PATCH_{n_patch}|>`, the end-of-points
        slot. It selected nothing, so it gets the classifier's own end-of-points index rather than
        a fabricated one.

      * `<|CENTER_PATCH|>` gets the same two shapes from its own family, `<|CENTER_PATCH_n|>`, when
        the checkpoint was converted with it.

    Left standard: triples anchored on `<|CORRESPONDING_PATCH|>`, which has no indexed family, and
    center triples on a checkpoint converted before `<|CENTER_PATCH_n|>` was minted. A triple comes
    out either fully extended or untouched.

    Returns `(ids, settled)`. `settled` is how many leading ids have their final value: streaming
    may not emit past it, because a patch token's substitution is not decided until its
    `<|POINT_LOC|>` lands, and a patch token at the very end could still turn out to be either an
    end-of-points marker or the start of a triple. `complete=False` says more tokens may follow, so
    a trailing patch token stays undecided rather than being read as end-of-points.
    """
    layout = getattr(config, "extended_token_layout", None) or {}
    if not layout:
        return list(token_ids), len(token_ids)
    patch_first, n_patch_slots = layout["PATCH"]
    subpatch_first, n_subpatch = layout["SUBPATCH"]
    loc_first, n_loc = layout["LOC"]
    n_patch = n_patch_slots - 1          # the last slot is end-of-points
    mask_id = layout["MASK"][0]
    center_first = layout["CENTER_PATCH"][0] if "CENTER_PATCH" in layout else None
    # Where each extendable patch token's family starts
    family = {config.point_patch_id: patch_first}
    if center_first is not None:
        family[config.center_point_id] = center_first
    grounding_ids = {config.point_patch_id, config.point_subpatch_id, config.point_loc_id,
                     config.seg_mask_id, config.center_point_id, config.corresponding_patch_id}

    def check(index, limit, what):
        if not 0 <= index < limit:
            raise ValueError(
                f"grounding: {what} index {index} is past the {limit} extended {what} tokens this "
                "checkpoint was converted with")
        return index

    out = list(token_ids)
    patch_at = subpatch_at = None
    run_first = patch_first     # the family of the patch token that opened the current run
    triple_ix = mask_ix = 0
    # Positions of a run that has begun but not yet resolved; the first of them is where streaming
    # has to stop.
    pending: list = []
    for position, token in enumerate(token_ids):
        following = token_ids[position + 1] if position + 1 < len(token_ids) else None
        if token in (config.point_patch_id, config.center_point_id,
                     config.corresponding_patch_id):
            if following is None and not complete:
                pending = [position]      # could still become a triple or an end-of-points marker
                break
            if following not in grounding_ids:
                # Nothing may follow an end-of-points patch, so this is one
                if token in family:
                    out[position] = family[token] + n_patch
                patch_at = subpatch_at = None
                pending = []
                continue
            # -1 marks the run as off-limits: a token with no family keeps its own token
            patch_at = position if token in family else -1
            run_first = family.get(token, patch_first)
            subpatch_at = None
            pending = [position]
        elif token == config.point_subpatch_id:
            subpatch_at = position
            pending.append(position)
        elif token == config.seg_mask_id:
            if mask_ix >= len(mask_anchors) and not complete:
                pending.append(position)  # the anchor rides the payload and has not arrived yet
                break
            if mask_ix < len(mask_anchors):
                anchor = int(mask_anchors[mask_ix])
                if patch_at is not None and patch_at >= 0:
                    out[patch_at] = run_first + check(anchor, n_patch, "patch")
                out[position] = mask_id
            mask_ix += 1
            patch_at = subpatch_at = None
            pending = []
        elif token == config.point_loc_id:
            if triple_ix >= len(triples) and not complete:
                pending.append(position)  # the triple rides the payload and has not arrived yet
                break
            if triple_ix >= len(triples):
                # More location tokens than recorded triples: the payload was truncated in transit,
                # and guessing an alignment here would silently relabel every later point.
                raise ValueError(
                    f"grounding: {sum(1 for t in token_ids if t == config.point_loc_id)} location "
                    f"tokens but {len(triples)} recorded triples, so the extended tokens cannot be "
                    "placed")
            patch, subpatch, loc = (int(v) for v in triples[triple_ix][:3])
            triple_ix += 1
            if patch_at is not None and patch_at >= 0 and subpatch_at is not None:
                out[patch_at] = run_first + check(patch, n_patch, "patch")
                out[subpatch_at] = subpatch_first + check(subpatch, n_subpatch, "sub-patch")
                out[position] = loc_first + check(loc, n_loc, "location")
            patch_at = subpatch_at = None
            pending = []
    return out, (pending[0] if pending else len(token_ids))



#: `PointLabel` values the input side needs. Mirrored rather than imported: this module is
#: deliberately free of model imports so it can be tested without torch.
_LABEL_STOP_POINTING = 0
_LABEL_PATCH = 1
_LABEL_CENTER_PATCH = 2
_LABEL_REGION_FOR_MASK = 3



def substitute_extended_token_ids(token_ids, triples, mask_anchors, config) -> list:
    """`_walk_extended` over a finished generation: every grounding token gets its final value."""
    return _walk_extended(token_ids, triples, mask_anchors, config)[0]


def substitute_extended_stream(token_ids, triples, mask_anchors, config) -> list:
    """The leading ids of a still-growing generation whose substitution is already final.

    Streaming may not emit past this: a patch token becomes `<|PATCH_n|>` or the end-of-points
    marker depending on what follows it, so text after an unresolved one would have to be taken
    back.
    """
    out, settled = _walk_extended(token_ids, triples, mask_anchors, config, complete=False)
    return out[:settled]

_BASE_GROUNDING_TOKENS = ("POINT_PATCH", "POINT_SUBPATCH", "POINT_LOC", "SEG_MASK", "CENTER_PATCH",
                          "CORRESPONDING_PATCH")
_BASE_GROUNDING_RE = re.compile("(" + "|".join(rf"<\|{t}\|>" for t in _BASE_GROUNDING_TOKENS) + ")")






def parse_extended_input_ids(token_ids, config, strict: bool = True) -> tuple:
    """Extended ids in a prompt, as base ids plus the register rows they stand for.

    Returns `(base_ids, rows)`:

    * `base_ids` -- `token_ids` with every extended id replaced by the plain grounding token it
      stands for, which is what the embedding matrix can actually gather and what the rest of the
      grounding machinery already recognises.
    * `rows` -- `[(offset, base_id, register_row), ...]`, one entry per grounding token, where
      `register_row` is `[patch, subpatch, loc, weight, rotate_by, label]` -- the register as
      `resolve_and_record` would have left it had the model chosen this point itself. `feedback_delta`
      reads only the columns relevant to each token, so one fully-populated row per point serves all
      three of its offsets.

    Weight is 0 on every row: these are prompt points, and `input_points_before` finds an input
    point by exactly that.

    `strict=False` reports nothing and raises nothing: malformed runs are dropped and only whole
    points produce rows. The id rewriting still happens either way, and must -- an extended id left
    in place indexes past the end of the embedding matrix. This exists because a raise from here is
    fatal: the call site is `embed_input_ids`, inside the model runner's forward, so an exception
    takes down EngineCore and every request sharing it rather than failing the one that caused it.
    Requests are screened by `validate_extended_text` first; this is what stops anything that gets
    past that from being an outage.
    """
    layout = getattr(config, "extended_token_layout", None) or {}
    if not layout:
        return list(token_ids), []
    patch_first, n_patch_slots = layout["PATCH"]
    subpatch_first, n_subpatch = layout["SUBPATCH"]
    loc_first, n_loc = layout["LOC"]
    mask_first = layout["MASK"][0]
    n_patch = n_patch_slots - 1
    # Each patch family's first id and the base token it stands for
    families = [(patch_first, config.point_patch_id)]
    if "CENTER_PATCH" in layout:
        families.append((layout["CENTER_PATCH"][0], config.center_point_id))

    def classify(token):
        """`(kind, index)` for an extended id, or None for anything else. A patch's index is
        `(base_id, patch)`, since the family decides which grounding token it stands for."""
        for first, base in families:
            if first <= token < first + n_patch_slots:
                index = token - first
                return ("EOP", base) if index == n_patch else ("PATCH", (base, index))
        if subpatch_first <= token < subpatch_first + n_subpatch:
            return "SUBPATCH", token - subpatch_first
        if loc_first <= token < loc_first + n_loc:
            return "LOC", token - loc_first
        if token == mask_first:
            return "MASK", None
        return None

    base_ids = list(token_ids)
    rows: list = []
    # (offset, (base, patch)) awaiting its sub-patch and location, or a mask, so a whole point
    # is emitted at once.
    pending = None

    def flush_incomplete():
        nonlocal pending
        if pending is not None and strict:
            raise ValueError(
                f"grounding: the extended patch token at position {pending[0]} is not followed by "
                "a sub-patch and a location. A point is all three tokens or none -- the model "
                "cannot resolve a patch it was handed.")
        pending = None

    for offset, token in enumerate(token_ids):
        found = classify(token)
        if found is None:
            flush_incomplete()
            continue
        kind, index = found
        if kind == "MASK":
            # A replayed segmentation answer: the mask's anchor is the patch just before it. Its
            # row takes native's `region_for_mask` label, so the mask token is fed the anchor's
            # feature but the anchor never seeds a later answer's rotation.
            base_ids[offset] = config.seg_mask_id
            if pending is None or len(pending) != 2 or pending[1][0] != config.point_patch_id:
                if strict:
                    raise ValueError(
                        f"grounding: <|MASK|> at position {offset} does not follow an extended "
                        "patch token, so there is no anchor for its mask.")
                pending = None
                continue
            patch_offset, (_, patch) = pending
            row = [patch, -1, -1, 0, 0, _LABEL_REGION_FOR_MASK]
            rows.append([patch_offset, config.point_patch_id, row])
            rows.append([offset, config.seg_mask_id, row])
            pending = None
            continue
        if kind == "EOP":
            flush_incomplete()
            base_ids[offset] = index
            rows.append([offset, index, [0, -1, -1, 0, 0, _LABEL_STOP_POINTING]])
            continue
        if kind == "PATCH":
            flush_incomplete()
            base, patch = index
            base_ids[offset] = base
            pending = (offset, (base, patch))
            continue
        if kind == "SUBPATCH":
            base_ids[offset] = config.point_subpatch_id
            if pending is None or len(pending) != 2:
                if strict:
                    raise ValueError(
                        f"grounding: the extended sub-patch token at position {offset} does not "
                        "follow a patch token, so there is nothing for it to select within.")
                pending = None
                continue
            pending = (*pending, offset, index)
            continue
        # LOC completes the point.
        base_ids[offset] = config.point_loc_id
        if pending is None or len(pending) != 4:
            if strict:
                raise ValueError(
                    f"grounding: the extended location token at position {offset} does not follow "
                    "a patch and a sub-patch token.")
            pending = None
            continue
        patch_offset, (patch_base, patch), subpatch_offset, subpatch = pending
        label = (_LABEL_CENTER_PATCH if patch_base == getattr(config, "center_point_id", None)
                 else _LABEL_PATCH)
        row = [patch, subpatch, index, 0, 0, label]
        for at, base in ((patch_offset, patch_base),
                         (subpatch_offset, config.point_subpatch_id),
                         (offset, config.point_loc_id)):
            rows.append([at, base, row])
        pending = None
    flush_incomplete()

    _fill_rotate_by(rows)
    return base_ids, rows


def _fill_rotate_by(rows) -> None:
    """Set column 4 on each row in place: the patch of the most recent earlier non-center row.

    `Molmo3GroundingPreprocessor._add_rotate_by`'s rule, and a function of row order alone -- which
    is why an extended prompt needs no side channel to reconstruct it. Rows belonging to one point
    share a list object, so writing it once covers all three of that point's offsets.
    """
    previous = 0
    seen: set = set()
    for _, _, row in rows:
        if id(row) in seen:
            continue        # already handled with the first offset of this point
        seen.add(id(row))
        # An end-of-points row is the register after it resolved, which resets the chain to 0 as
        # `resolve_and_record` does; `restore_register` hands it to the next answer's first patch
        row[4] = 0 if row[5] == _LABEL_STOP_POINTING else previous
        if row[5] != _LABEL_CENTER_PATCH:
            previous = row[0]


def resolve_max_tokens(request) -> int | None:
    """`max_completion_tokens` as the `max_tokens` a request should actually get, or None.

    The openai client sends `max_completion_tokens` -- `max_tokens` is deprecated and the client
    stopped sending it -- and vllm-omni never looks at it. Its `_apply_request_overrides` copies a
    fixed whitelist of fields onto the sampling params (`entrypoints/openai/serving_chat.py`), and
    that set holds `max_tokens` but not `max_completion_tokens`, so nothing sets the cap and it stays
    at `SamplingParams()`'s own default of **16**. Every request from a stock client is then cut off
    after 16 tokens with `finish_reason == "length"` -- which for a Molmo3 pointing answer lands
    mid-tag more often than not, since a dozen of those tokens go inside one `<points coords="...">`.

    Plain vLLM's chat path has no such gap (it prefers `max_completion_tokens` when building the
    cap), so this is vllm-omni's to fix and ours to work around.

    Returns None when there is nothing to do -- no `max_completion_tokens`, or a `max_tokens` the
    client set itself, which wins. `model_fields_set` is what separates a value the client sent from
    a default it never mentioned; `model_extra` covers a protocol class that never declared the
    field, where pydantic's `extra="allow"` parks it instead.
    """
    if "max_tokens" in (getattr(request, "model_fields_set", None) or ()):
        return None
    wanted = getattr(request, "max_completion_tokens", None)
    if wanted is None:
        wanted = (getattr(request, "model_extra", None) or {}).get("max_completion_tokens")
    if wanted is None:
        return None
    try:
        return int(wanted)
    except (TypeError, ValueError):
        return None  # not a number; leave it to upstream validation to complain about


def fallback_max_tokens(request, max_model_len) -> int | None:
    """What to give a request that asked for no output limit at all, or None to leave it alone.

    A client that sends neither `max_tokens` nor `max_completion_tokens` is not asking for 16 tokens;
    it is asking for no limit. vllm-omni gives it `SamplingParams()`'s default of 16 anyway, because
    its override pass only copies fields the request actually set. Plain vLLM instead falls back to
    the server's own default and clamps that to `max_model_len - prompt_len`, so "unset" means "as
    much as the context allows" -- which is what this restores.

    Applied to the sampling params, NEVER to the request. The context-length checks in
    `vllm/renderers/params.py` read `max_completion_tokens`/`max_tokens` off the request and reject
    when prompt + output would exceed the window; an unset request validates as output=0 and always
    passes. Writing this value onto the request would therefore turn every no-limit request into a
    400 on a long prompt -- verified: `max_tokens=max_model_len` is rejected, not clamped.
    """
    if max_model_len is None:
        return None
    if getattr(request, "max_tokens", None) is not None:
        return None
    if resolve_max_tokens(request) is not None:
        return None  # a max_completion_tokens that the request-side patch will have applied
    try:
        return int(max_model_len)
    except (TypeError, ValueError):
        return None


def strip_unclosed_tag(text: str) -> str:
    """Drop a trailing grounding tag whose closing tag never arrived.

    What a generation cut short by `max_tokens` leaves behind. The tag parser needs the close to know
    how many points the tag owns, so it declines to decode it -- and the coord string it leaves in
    the text is `<|POINT_PATCH|>` machinery whose visible digits are point *ids*, not a reference a
    client can use. Only a tag that got as far as its `coords="` is dropped; a shorter piece of a `<`
    is still ordinary text.

    ONLY safe on a response that really was cut off, which is why every caller gates on
    `finish_reason == "length"`. An undecoded tag is not proof of truncation: `extract_grounding`
    leaves the raw tag in place whenever it builds no grounding at all -- every point skipped as
    out of range, no masks, a box whose params came up short -- and those are complete responses. On
    one of them this would cut the tag *and everything after it* with no finish_reason to explain
    the gap.
    """
    cut = len(text)
    for opener in TAG_OPENERS:
        at = text.rfind(opener)
        closing = f"</{opener[1:opener.index(' ')]}>"
        if at >= 0 and closing not in text[at:] and '"/>' not in text[at:]:
            cut = min(cut, at)
    return text[:cut]




#: `type` -> the tag name the trained text uses. Only the kinds Phase 2 can rebuild are listed;
#: anything else is refused rather than guessed at, because a prompt that tokenizes differently
#: still runs and only produces a worse answer.
GROUNDING_TAG_NAMES = {
    "points": "points",
    "points_3d": "points3d",
    "points_normal": "pointsn",
    "video_points": "points",
    "video_tracks": "tracks",
    "segmentation": "seg",
    "bounding_boxes_3d": "box3d",
    "dopoints": "dopoints",
}

#: The marker `json_objects` puts in `text` for an element, e.g. `<points id="1">label</points>`.
GROUNDING_MARKER_RE = re.compile(
    r'<(points|points3d|pointsn|tracks|seg|box3d|dopoints) id="(\d+)">(.*?)</\1>', re.DOTALL)

def render_grounding_text(document) -> str:
    """The trained text for an assistant turn, rebuilt from a `json_objects` document.

    Each `<points id="N">label</points>` marker in `document["text"]` is replaced by element N's
    `text`, the tag exactly as the model emitted it, so the prompt tokenizes to what the model
    produced. Refuses an element with no `text` rather than dropping the grounding silently. A
    marker with no matching element is left as it is: a visible stray tag beats a confidently
    wrong prompt.
    """
    by_id = {el.get("grounding_id"): el for el in document.get("multi_modal") or ()}

    def replace(match):
        element = by_id.get(int(match.group(2)))
        if element is None:
            return match.group(0)
        text = element.get("text")
        if not isinstance(text, str):
            raise ValueError(
                f"grounding {match.group(2)} carries no `text`, so the tag the model emitted "
                "cannot be rebuilt. Send the element back as the server returned it.")
        return text

    return GROUNDING_MARKER_RE.sub(replace, document.get("text", ""))




#: The extended tokens as they appear in text. `PATCH` covers the end-of-points marker too; which
#: index that is depends on the checkpoint, so `validate_extended_text` treats the last one it can
#: see structurally rather than by number.
_EXTENDED_TOKEN_RE = re.compile(r"<\|(CENTER_PATCH|PATCH|SUBPATCH|LOC|MASK)(?:_(\d+))?\|>")


#: A client's grounding arrives as a JSON object with this key, in an ordinary `text` content part.
#: Specific enough not to fire on prose, and the same vocabulary `json_objects` emits.
INPUT_GROUNDING_KEY = "multi_modal"

def image_urls(messages) -> list:
    """The URL of every `image_url` part in `messages`, in request order -- the order `mm_ix` counts.

    A non-URL image part gets None: it still occupies an index, but has no size to read.
    """
    urls = []
    for message in messages or ():
        for part in _content_parts(message):
            if _is_image_part(part):
                image_url = part.get("image_url")
                urls.append(image_url.get("url") if isinstance(image_url, dict) else image_url)
    return urls


def place_input_points(messages, render_document) -> int:
    """Replace each grounding a client sent as JSON in a user turn with its extended-token tag.

    Returns how many texts were rewritten. Mutates in place, before anything tokenizes the request.

    `render_document(document, images_before)` renders one `{"text"?, "multi_modal"}` object the
    way `document.render_document` does. `images_before` is how many images precede the text, so
    a point naming a later image is refused: its tokens would reach the model before the image.
    Assistant turns are skipped; an echoed `json_objects` document is `rewrite_echoed_groundings`'.
    """
    images_seen = rewritten = 0
    for message in messages or ():
        get = (message.get if isinstance(message, dict)
               else lambda k, d=None, _m=message: getattr(_m, k, d))
        content = get("content")
        user = get("role") == "user"
        if isinstance(content, str):
            if user and INPUT_GROUNDING_KEY in content:
                placed = render_input_points(content, render_document, images_seen)
                if placed != content:
                    if isinstance(message, dict):
                        message["content"] = placed
                    else:
                        message.content = placed
                    rewritten += 1
            continue
        for part in _content_parts(message):
            if _is_image_part(part):
                images_seen += 1
            elif (user and part.get("type") == "text"
                  and INPUT_GROUNDING_KEY in (part.get("text") or "")):
                placed = render_input_points(part["text"], render_document, images_seen)
                if placed != part["text"]:
                    part["text"] = placed
                    rewritten += 1
    return rewritten


def render_input_points(prompt: str, render_document, images_before: int) -> str:
    """`prompt` with each JSON grounding object replaced by its rendering. Anything that is not
    one of our objects is left exactly as it was: a `{` in prose must not become an error."""
    if INPUT_GROUNDING_KEY not in prompt:
        return prompt
    out, at = [], 0
    for start, end, document in _json_objects_in(prompt):
        out.append(prompt[at:start])
        out.append(render_document(document, images_before))
        at = end
    out.append(prompt[at:])
    return "".join(out)


def _content_parts(message) -> list:
    content = (message.get("content") if isinstance(message, dict)
               else getattr(message, "content", None))
    return [p for p in content if isinstance(p, dict)] if isinstance(content, list) else []


def _is_image_part(part) -> bool:
    return part.get("type") in ("image_url", "image_pil", "image_embeds", "input_image")








def _json_objects_in(text):
    """`(start, end, parsed)` for each top-level JSON object in `text` holding our key.

    Scanned by brace matching rather than by regex: the payload nests, and a regex that matches
    balanced braces is worse than a six-line scanner. Anything that does not parse, or parses
    without our key, is skipped -- prose containing a `{` is not an error.
    """
    depth = start = 0
    in_string = escaped = False
    for position, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"' and depth:                # a quote in prose opens no string
            in_string = True
        elif char == "{":
            if depth == 0:
                start = position
            depth += 1
        elif char == "}":
            if depth == 0:
                continue
            depth -= 1
            if depth == 0:
                chunk = text[start:position + 1]
                try:
                    parsed = json.loads(chunk)
                except ValueError:
                    continue
                if isinstance(parsed, dict) and INPUT_GROUNDING_KEY in parsed:
                    yield start, position + 1, parsed


def extended_patch_count(config) -> int:
    """How many real patches the extended tokens name; that index is end-of-points."""
    layout = getattr(config, "extended_token_layout", None) or {}
    if "PATCH" in layout:
        return layout["PATCH"][1] - 1
    return getattr(config, "extended_patch_tokens", None) or 32768


def validate_extended_text(text, n_patch: int | None = None, center_patch: bool = True):
    """Why this text would be refused as a prompt, or None if it would not.

    Mirrors the state machine in `parse_extended_input_ids`, over the text rather than token ids,
    so a bad prompt can be turned away before anything tokenizes it.

    `center_patch` says whether the checkpoint has `<|CENTER_PATCH_n|>`; without it those strings
    would tokenize as plain text and the box would silently lose its center.

    That matters more than it looks. `parse_extended_input_ids` runs inside `embed_input_ids`,
    which runs inside the model runner's forward -- and a raise there is fatal to EngineCore, not
    to the request. One malformed prompt restarts the container and takes every concurrent request
    with it. Observed, not theorised.

    Standard grounding tokens are refused outright: nothing we return carries them, and one in a
    prompt has no recorded selection, which `forward` cannot survive.
    """
    if not isinstance(text, str) or "<|" not in text:
        return None
    n_patch = extended_patch_count(None) if n_patch is None else n_patch
    standard = _BASE_GROUNDING_RE.search(text)
    if standard:
        return (f"{standard.group(0)} at offset {standard.start()} is a grounding token the model "
                "emits, not one a prompt can carry. Send groundings back as `json_objects` elements "
                "or in the extended format.")

    pending = None   # "patch" or "center" once one is open, "subpatch" once that is matched
    for match in _EXTENDED_TOKEN_RE.finditer(text):
        kind, index = match.group(1), match.group(2)
        if kind == "MASK":
            if pending != "patch":
                return (f"the <|MASK|> at offset {match.start()} does not follow an extended patch "
                        "token, so there is no anchor for its mask.")
            pending = None
            continue
        if index is None:
            continue   # `<|PATCH|>` with no index is not an extended token
        if kind == "CENTER_PATCH" and not center_patch:
            return ("this checkpoint was converted without <|CENTER_PATCH_n|> tokens; re-convert it "
                    "to send 3D box centers in a prompt.")
        if kind in ("PATCH", "CENTER_PATCH"):
            if pending is not None:
                return (f"the extended patch token at offset {match.start()} is not followed by a "
                        "sub-patch and a location; a point is all three tokens or none.")
            # The end-of-points marker stands alone and opens nothing.
            pending = (None if int(index) >= n_patch
                       else "center" if kind == "CENTER_PATCH" else "patch")
        elif kind == "SUBPATCH":
            if pending not in ("patch", "center"):
                return (f"the extended sub-patch token at offset {match.start()} does not follow a "
                        "patch token, so there is nothing for it to select within.")
            pending = "subpatch"
        elif kind == "LOC":
            if pending != "subpatch":
                return (f"the extended location token at offset {match.start()} does not follow a "
                        "patch and a sub-patch token.")
            pending = None
    if pending is not None:
        return ("the extended patch token near the end of the prompt is not followed by a "
                "sub-patch and a location; a point is all three tokens or none.")
    return None


def message_texts(content):
    """Every text string in one message's `content`, whatever shape it arrived in.

    A text-only turn is a bare string; any turn carrying an image is a list of parts, and each part
    is a dict or a pydantic model depending on how far vLLM has parsed the request. Grounding tokens
    can sit in any of those texts, so all of them have to be screened -- checking only the bare
    string case leaves every multimodal request, which is every real grounding request, unscreened.
    """
    if isinstance(content, str):
        return [content]
    if not isinstance(content, (list, tuple)):
        return []   # not a shape that carries text; iterating a dict would yield its keys
    texts = []
    for part in content:
        if isinstance(part, str):
            texts.append(part)
            continue
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        if isinstance(text, str):
            texts.append(text)
    return texts



def mixes_images_and_video(messages) -> bool:
    """Whether a chat request carries both images and a video, which Molmo3 serves exclusively.

    Checked on the request, not in the multimodal processor: vLLM's startup profiling feeds the
    processor every modality at once, so a check there kills the engine before it serves anything.
    Parts are dicts or pydantic models depending on how far vLLM has parsed them (see
    `message_texts`).
    """
    kinds = set()
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
        if not isinstance(content, (list, tuple)):
            continue
        for part in content:
            kind = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
            if isinstance(kind, str):
                kinds.add(kind.split("_")[0])
    return {"image", "video"} <= kinds

def rewrite_echoed_groundings(messages) -> int:
    """Replace each echoed `json_objects` document in `messages` with the text it stands for.

    Returns how many were rewritten. Mutates in place, which is what the request object downstream
    reads.

    A client that echoes an assistant turn verbatim otherwise puts JSON braces into the prompt --
    out of distribution, since the model was never trained on a turn shaped like that -- and the
    grounding tokens the next turn needs are inside the data rather than in the text. Both are
    fixed by rebuilding the trained text here, before anything tokenizes it.

    Only assistant messages are considered, and only ones that parse as one of our documents: a
    dict with a string `text` and a list `multi_modal`. A document's `tokens`, when present, is the
    turn exactly as generated and is used as is, ignoring any edit to `text` or the elements.
    Otherwise the text is rebuilt from them, and a document whose groundings cannot be rebuilt
    raises ValueError rather than serving a prompt that differs from what the model emitted.
    """
    rewritten = 0
    for message in messages or ():
        get = (message.get if isinstance(message, dict)
               else lambda k, d=None, _m=message: getattr(_m, k, d))
        if get("role") != "assistant":
            continue
        content = get("content")
        if not isinstance(content, str) or "multi_modal" not in content:
            continue
        try:
            document = json.loads(content)
        except ValueError:
            continue
        if not (isinstance(document, dict) and isinstance(document.get("text"), str)
                and isinstance(document.get("multi_modal"), list)):
            continue
        # `tokens`, the whole turn as the model produced it, wins over the text and elements
        tokens = document.get("tokens")
        text = tokens if isinstance(tokens, str) else render_grounding_text(document)
        if isinstance(message, dict):
            message["content"] = text
        else:
            message.content = text
        rewritten += 1
    return rewritten


def name_groundings_in_stream(text: str, elements, next_id: int) -> tuple:
    """`text` with each `<|PLACEHOLDER|>` replaced by its element's marker. `(text, next_id)`.

    The streaming collapser reports a closed tag as one placeholder plus one element; the finished
    document names that element `<points id="N">label</points>`. This is what keeps the two the
    same, so a client cannot tell whether it streamed the response or not.

    Ids count from 1 across the whole response, matching `identify_groundings` on the other path.
    If the placeholders and elements do not pair up one for one, the text is left exactly as it is:
    the pairing is then unknown, and a guessed id would label the wrong grounding.
    """
    if PLACEHOLDER not in text:
        return text, next_id
    pieces = text.split(PLACEHOLDER)
    if len(pieces) - 1 != len(elements):
        return text, next_id

    out = [pieces[0]]
    for element, tail in zip(elements, pieces[1:]):
        tag = GROUNDING_TAG_NAMES.get(element.get("type"), element.get("type"))
        out.append(f'<{tag} id="{next_id}">{element.get("label") or ""}</{tag}>')
        out.append(tail)
        next_id += 1
    return "".join(out), next_id


class JsonObjectsStream:
    """Assembles a `json_objects` document across streaming deltas, text first.

    `json` mode sends its whole document in one delta at the end, because nothing can be said until
    the last token. `json_objects` can do better for the text: `text` is the document's first key,
    so the object can be opened and the prose appended as it arrives. The groundings still land at
    the end -- a JSON document is appended to in key order, and they come after. That is level 0,
    and it is as far as this envelope goes; `docs/molmo3-parts-envelope.md` covers why, and what an
    ordered array would buy.

    The property worth protecting is that the deltas concatenate to *exactly* the document the
    non-streaming path would have sent, byte for byte. A client must not be able to tell which route
    it took. `finish` enforces that by emitting the real document's remainder rather than building
    an ending of its own.
    """

    PREFIX = '{"text": "'

    def __init__(self):
        self.sent = ""

    def feed(self, text: str) -> str:
        """The delta for `text` arriving, escaped, opening the document on the first call."""
        if not text:
            return ""
        # Escaped by `json.dumps` itself rather than by hand: the final document is dumped the same
        # way, and the two have to agree character for character or the concatenation is not it.
        chunk = ("" if self.sent else self.PREFIX) + json.dumps(text)[1:-1]
        self.sent += chunk
        return chunk

    def finish(self, document: str) -> str:
        """Whatever is left of the finished document after what has already gone out."""
        if document.startswith(self.sent):
            return document[len(self.sent):]

        # The stream and the finished document disagree, so the prefix already on the wire is not
        # one. Nothing sent can be taken back, so close the string that was opened and append the
        # real document's own fields -- the text a client sees is then wrong, but it parses, and
        # this says so where a silent malformed body would not.
        print("[molmo3] grounding: the streamed text diverged from the finished document; the "
              "response is being closed so it still parses, but its text is unreliable", flush=True)
        try:
            rest = json.loads(document)
        except ValueError:
            rest = {}
        rest.pop("text", None)
        tail = json.dumps(rest)
        opened = self.sent.startswith(self.PREFIX) or not self.sent
        return ('"' + ("," if rest else "") + tail[1:]) if opened else document


def strip_response_format(request, mode) -> bool:
    """Clear `response_format` when the mode builds its own document. Whether it did.

    vLLM honours `response_format` by masking the sampler to a grammar, and that cannot work here:
    the model does not generate the JSON -- it generates `<points coords="...">` plus payload
    tensors, and the server constructs the document afterwards. Worse, the grounding head already
    owns the sampler (`constrain` masks to grounding ids after a patch token), so a JSON grammar on
    top makes the tags never appear and pointing break outright.

    So the schema is a client-side validation contract here, not a server-side guarantee:
    conformance comes from the server constructing conforming output. Deliberately loud at the call
    site rather than silent, because a caller who believes decoding is constrained and finds it is
    not has no other way to tell.
    """
    if mode not in DOCUMENT_MODES or getattr(request, "response_format", None) is None:
        return False
    request.response_format = None
    return True
















class GroundingStreamCollapser:
    """Collapse each grounding tag in a streamed completion to one `<|PLACEHOLDER|>`, as it closes.

    Fed the text a completion has produced so far (decoded with the specials KEPT -- they are what
    the tag parser counts points by) plus the payload rows that arrived with it. Returns the text to
    put on the wire and the elements that just became complete, so a client can rely on placeholders
    and elements matching one for one -- barring a model that emits the literal `<|PLACEHOLDER|>`.

    Everything from a `<` up to the tag's close is held back rather than streamed: the text inside
    the tag is the coordinate machinery, and the client is getting the decoded element instead. Text
    outside a tag streams the moment it arrives.

    `parse(span, rows)` returns `(text, elements)` for one candidate span -- `extract_grounding`'s
    output, which is a lone `<|PLACEHOLDER|>` and one element exactly when the span decoded cleanly.
    Anything else (no element, several, a span that was never a tag) is released as the raw text the
    model actually produced, which is what this did for every response before.
    """

    def __init__(self, parse):
        self.parse = parse
        self.pending = ""
        self.buffering = False
        self.rows: dict = {}

    def feed(self, text: str = "", rows: dict | None = None) -> tuple:
        """`(text_to_emit, elements_that_completed)` for one chunk's worth of new output."""
        for key, values in (rows or {}).items():
            if values:
                self.rows.setdefault(key, []).extend(values)
        self.pending += text

        out_text, out_elements = [], []
        while self.pending:
            if not self.buffering:
                start = self.pending.find("<")
                if start < 0:
                    out_text.append(self.pending)
                    self.pending = ""
                    break
                out_text.append(self.pending[:start])
                self.pending = self.pending[start:]
                self.buffering = True
                continue

            status, end = self._span_status()
            if status == "incomplete":
                break
            if status == "invalid":
                # Not a tag opener, so the `<` is ordinary text. Release just that character and
                # rescan the rest, which may itself hold the real tag.
                out_text.append(self.pending[0])
                self.pending = self.pending[1:]
                self.buffering = False
                continue

            span, self.pending = self.pending[:end], self.pending[end:]
            self.buffering = False
            text_out, elements = self._parse_span(span)
            out_text.append(text_out)
            out_elements.extend(elements)

        # Rows that arrived outside a tag belong to nothing the parser can attach them to, and rows
        # consumed by a span are spent. Either way an open buffer is the only thing that keeps them.
        if not self.buffering:
            self.rows.clear()
        return "".join(out_text), out_elements

    def flush(self, drop_unclosed: bool = False) -> tuple:
        """Release whatever is still held back, as raw text. Nothing half-parsed is guessed at.

        `drop_unclosed` throws away a span that got as far as its `coords="` instead of releasing it
        -- the same rule `strip_unclosed_tag` applies on the non-streaming path, and gated on the
        same signal. It has to be gated: `points`, `points3d` and `pointsn` may legitimately end
        without a closing tag, so an ungated drop would silently delete a *complete* label-less
        answer, which never completes in `_span_status` and so is always pending here.
        """
        text, self.pending, self.buffering = self.pending, "", False
        self.rows.clear()
        if drop_unclosed and text.startswith(TAG_OPENERS):
            return "", []
        return text, []

    def _parse_span(self, span: str) -> tuple:
        try:
            text, elements = self.parse(span, self.rows)
        except Exception as e:
            # A response that has already been generated must not be lost to a decode error, so the
            # span goes out as the text the model produced. print, not logger: this module's name is
            # outside vLLM's `vllm.*` namespace, whose handlers are the only ones configured.
            print(f"[molmo3] grounding: could not decode a streamed tag: {e!r}", flush=True)
            return span, []
        if text == PLACEHOLDER and len(elements) == 1:
            return PLACEHOLDER, elements
        return span, []

    def _span_status(self) -> tuple:
        """Whether `self.pending` is a whole tag yet: `(status, end_index)`.

        `incomplete` means it could still become one and more text may arrive; `invalid` means it
        never can. A tag needs its `">` (the end of the coord string, which the specials inside make
        unsearchable for anything else) and then its own closing tag -- or it self-closes with `"/>`.
        """
        buf = self.pending
        for opener in TAG_OPENERS:
            if buf.startswith(opener):
                quote = buf.find('"', len(opener))
                if quote < 0 or len(buf) < quote + 3:
                    return "incomplete", None
                if buf.startswith('"/>', quote):
                    return "complete", quote + 3
                coords_end = buf.find('">', len(opener))
                if coords_end < 0:
                    return "incomplete", None
                closing = f"</{opener[1:opener.index(' ')]}>"
                close_at = buf.find(closing, coords_end)
                if close_at < 0:
                    return "incomplete", None
                return "complete", close_at + len(closing)
            if opener.startswith(buf):
                return "incomplete", None
        return "invalid", None


async def collapse_grounding_stream(chunks, update, flush):
    """Relay `chunks` with each choice's `delta.content` replaced by its collapsed text.

    `update(index)` and `flush()` return `(text, elements)` for one choice; `flush` runs once at the
    end so a tag still open when the model stopped is released rather than swallowed.

    A chunk whose every choice collapsed to an empty `content` and carries nothing else is dropped
    rather than emitted: a tag held back for a dozen tokens would otherwise put a dozen `""` deltas
    on the wire, and in `json` mode -- where nothing can be said until the last token -- every
    content chunk of the whole response would be one. `_says_nothing` is what decides, and it keeps
    the chunk on any doubt, because `finish_reason`, `usage` and `logprobs` ride on these too.
    """
    template = None
    async for chunk in chunks:
        if chunk.startswith(DONE_PREFIX):
            if template is not None:
                leftovers = {
                    index: value for index, value in (flush() or {}).items()
                    if value[0] or value[1]
                }
                if leftovers:
                    yield build_final_grounding_chunk(template, leftovers)
            yield chunk
            continue
        if not chunk.startswith(DATA_PREFIX):
            yield chunk
            continue

        template = chunk
        payload = json.loads(chunk[len(DATA_PREFIX):])
        rewritten = False
        for choice in payload.get("choices", []):
            delta = choice.get("delta")
            if not isinstance(delta, dict) or delta.get("content") is None:
                continue
            text, elements = update(choice.get("index", 0))
            delta["content"] = text
            if elements:
                delta["grounding"] = elements
            rewritten = True
        if rewritten and _says_nothing(payload):
            continue
        yield f"{DATA_PREFIX}{json.dumps(payload)}\n\n" if rewritten else chunk


def _says_nothing(payload) -> bool:
    """Whether a rewritten chunk has anything left for a client after its content became `""`.

    Deliberately a whitelist of what may be empty rather than a blacklist of what must be kept: any
    key this does not know about, holding any value, keeps the chunk on the wire. `finish_reason`,
    `usage`, `logprobs`, `token_ids` and a role or tool-call delta all ride on content chunks, and
    dropping one of those would be a real loss -- where dropping an empty delta is only quieter.
    """
    if payload.get("usage") is not None:
        return False
    choices = payload.get("choices") or []
    if not choices:
        return False  # nothing was rewritten here anyway; not this function's chunk to judge
    for choice in choices:
        delta = choice.get("delta")
        if not isinstance(delta, dict) or delta.get("content"):
            return False
        if any(key != "content" and value is not None for key, value in delta.items()):
            return False
        if any(key not in ("index", "delta") and value is not None for key, value in choice.items()):
            return False
    return True


def build_final_grounding_chunk(template: str, leftovers: dict) -> str:
    """One last chunk carrying whatever `flush` released, shaped like the ones around it.

    `template` is the last real chunk seen on the wire; reusing its id/model/created is what keeps
    the extra chunk consistent with the stream instead of guessing those fields.
    """
    chunk = json.loads(template[len(DATA_PREFIX):])
    chunk["choices"] = []
    for index, (text, elements) in sorted(leftovers.items()):
        delta = {"content": text}
        if elements:
            delta["grounding"] = elements
        chunk["choices"].append({"index": index, "delta": delta, "finish_reason": None})
    chunk.pop("usage", None)  # belongs to the chunk it was measured on, not to this one
    return f"{DATA_PREFIX}{json.dumps(chunk)}\n\n"
