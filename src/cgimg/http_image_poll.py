"""Keep a copied prompt in image tool arguments out of poll refusal text."""
import json


def poll_policy_error(document, *, prompt, check):
    for node in (document.get("mapping") or {}).values():
        refusal = check({"mapping": {"node": node}})
        if not refusal:
            continue
        message = node["message"]
        content = message.get("content")
        # A plain assistant/tool response, an error, or a mixture of tool
        # arguments and additional text must retain the upstream classification.
        if ((message.get("author") or {}).get("role") != "assistant"
                or message.get("recipient") not in ("image_gen", "image_gen.text2im")
                or message.get("status") not in (None, "in_progress", "finished_successfully")
                or message.get("metadata")
                or not isinstance(content, dict) or content.get("content_type") != "code"
                or content.get("parts") or not isinstance(content.get("text"), str)):
            return refusal
        try:
            fields = json.loads(content["text"], object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            return refusal
        if not isinstance(fields, tuple):
            return refusal
        args = dict(fields)
        if (len(args) != len(fields) or args.get("prompt") != prompt
                or args.keys() - {"prompt", "size", "n", "referenced_image_ids"}):
            return refusal
        # Only the exact submitted prompt is an echo. Keep checking other
        # argument values as well as messages elsewhere in the conversation.
        args["prompt"] = ""
        remaining = {**message, "content": {**content, "text": json.dumps(args, ensure_ascii=False)}}
        refusal = check({"mapping": {"node": {"message": remaining}}})
        if refusal:
            return refusal
    return ""
