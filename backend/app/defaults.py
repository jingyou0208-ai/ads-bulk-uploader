"""Built-in defaults for the uploader: the NIL keyword group and a generic welcome message.
Interest keyword groups are made per account in Copy Library."""
import json

KEYWORD_GROUPS = {
    "5": {"label": "NIL (no keyword targeting)", "interests": []},
}
KEYWORD_GROUPS_BY_ACCOUNT: dict[str, dict] = {}
KEYWORD_GROUPS_STRENGTH_RETARGET: dict[str, dict] = {}

PAGE_WELCOME_MESSAGE = json.dumps({
    "type": "VISUAL_EDITOR",
    "version": 2,
    "landing_screen_type": "welcome_message",
    "media_type": "text",
    "text_format": {
        "customer_action_type": "quick_replies",
        "message": {
            "text": "Hi {{user_first_name}}! 点击以下按钮了解更多详情",
            "quick_replies": [{"content_type": "text", "title": "我要了解", "payload": "WELCOME"}],
            "is_eligible_for_customized_greeting": False,
        },
    },
})
STRENGTH_WELCOME_NORMAL = PAGE_WELCOME_MESSAGE
STRENGTH_WELCOME_RETARGET = PAGE_WELCOME_MESSAGE
MY3_WELCOME_MESSAGE = PAGE_WELCOME_MESSAGE
