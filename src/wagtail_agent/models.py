from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class AgentSettings(models.Model):
    """The AI provider and house style, set in the admin (Settings -> AI agent).

    One row. Values in ``settings.WAGTAIL_AGENT`` and the WAGTAIL_AGENT_API_KEY
    environment variable take priority over it.
    """

    class Provider(models.TextChoices):
        ANTHROPIC = "anthropic", _("Anthropic (Claude)")
        OPENAI = "openai", _("OpenAI (GPT)")
        GEMINI = "gemini", _("Google Gemini")
        GROQ = "groq", _("Groq")
        OPENROUTER = "openrouter", _("OpenRouter")
        CUSTOM = "custom", _("Other (OpenAI-compatible API)")

    enabled = models.BooleanField(_("enable the AI agent"), default=True)
    provider = models.CharField(_("provider"), max_length=20, choices=Provider.choices, default=Provider.ANTHROPIC)
    api_key = models.CharField(_("API key"), max_length=500, blank=True)
    model = models.CharField(
        _("model"), max_length=200, blank=True, help_text=_("Leave empty for the provider's suggested model.")
    )
    base_url = models.URLField(
        _("API address"),
        blank=True,
        help_text=_("Only for “Other”: the address the API is served at, e.g. https://example.com/v1"),
    )
    daily_token_budget = models.PositiveIntegerField(
        _("daily token budget per user"),
        null=True,
        blank=True,
        help_text=_(
            "How many tokens one person may use per day; tokens read from the provider's cache "
            "count as a tenth. 0 means no limit. Leave empty for 2,000,000 (about 50 messages)."
        ),
    )
    instructions = models.TextField(
        _("site instructions"),
        blank=True,
        help_text=_(
            "Added to every conversation: what the site is, its audience, tone and rules. "
            "E.g. “Formal Arabic. News titles under 80 characters. Always add an English summary.”"
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("AI agent settings")
        verbose_name_plural = _("AI agent settings")

    def __str__(self):
        return f"{self.get_provider_display()} {self.model}".strip()

    @classmethod
    def load(cls):
        return cls.objects.filter(pk=1).first() or cls(pk=1)


class Conversation(models.Model):
    """One chat between a user and the agent. Only its user sees it."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    title = models.CharField(_("title"), max_length=255, blank=True)
    # Older turns, summarised so long chats stay within the model's context.
    summary = models.TextField(blank=True)
    # Messages with an id up to this one are covered by ``summary``.
    summarized_upto = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = _("conversation")
        default_permissions = ()
        permissions = [("use_agent", "Can use the AI agent")]

    def __str__(self):
        return self.title or f"#{self.pk}"


class Message(models.Model):
    """One entry of a conversation, in a provider-neutral form.

    ``raw`` keeps the provider's own content blocks (e.g. Claude's thinking
    blocks), replayed unchanged to the same provider and model.
    """

    class Role(models.TextChoices):
        USER = "user", _("User")
        ASSISTANT = "assistant", _("Assistant")
        TOOL = "tool", _("Tool result")
        # Something that happened outside the model, e.g. the user confirmed a card.
        EVENT = "event", _("Event")

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=16, choices=Role.choices)
    content = models.TextField(blank=True)
    # assistant: [{"id", "name", "arguments"}]
    tool_calls = models.JSONField(default=list, blank=True)
    # tool: the call this is the result of
    tool_call_id = models.CharField(max_length=200, blank=True)
    tool_name = models.CharField(max_length=100, blank=True)
    is_error = models.BooleanField(default=False)
    # tool: a short line about the result, shown in the chat
    summary = models.CharField(max_length=500, blank=True)
    # assistant: what went wrong, shown to the user (the provider failed, a limit was hit)
    error = models.TextField(blank=True)
    raw = models.JSONField(null=True, blank=True)
    # user: [{"upload_id", "kind", "name"}] files attached to the message
    attachments = models.JSONField(default=list, blank=True)
    provider = models.CharField(max_length=20, blank=True)
    model = models.CharField(max_length=200, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.role}: {self.content[:50]}"


class Proposal(models.Model):
    """A change the agent proposes; nothing is written until the user confirms it."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Waiting for confirmation")
        CONFIRMED = "confirmed", _("Done")
        REJECTED = "rejected", _("Cancelled")
        FAILED = "failed", _("Failed")
        SUPERSEDED = "superseded", _("Replaced by a newer proposal")

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="proposals")
    message = models.ForeignKey(Message, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    # [{"tool", "arguments", "call_id", "title", "rows", "warnings", "state", "preview"}],
    # run together in one transaction when the user confirms.
    actions = models.JSONField(default=list)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    result = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"Proposal #{self.pk} ({self.status})"

    @property
    def is_pending(self):
        return self.status == self.Status.PENDING


class AuditEntry(models.Model):
    """Every tool the agent ran, and for whom: Reports -> AI agent activity."""

    class Kind(models.TextChoices):
        READ = "read", _("Read")
        WRITE = "write", _("Change")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+", verbose_name=_("user")
    )
    conversation = models.ForeignKey(Conversation, null=True, on_delete=models.SET_NULL, related_name="+")
    tool = models.CharField(_("tool"), max_length=100, db_index=True)
    kind = models.CharField(_("kind"), max_length=8, choices=Kind.choices)
    arguments = models.JSONField(default=dict)
    ok = models.BooleanField(default=True)
    summary = models.TextField(_("result"), blank=True)
    # The message the user wrote that led to this action.
    prompt = models.TextField(blank=True)
    created_at = models.DateTimeField(_("date"), auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = _("AI agent action")
        verbose_name_plural = _("AI agent activity")

    def __str__(self):
        return f"{self.tool} by {self.user_id}"


class UsageRecord(models.Model):
    """Tokens spent by one model call, for the daily budget and the cost counter."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    conversation = models.ForeignKey(Conversation, null=True, on_delete=models.SET_NULL, related_name="+")
    provider = models.CharField(max_length=20)
    model = models.CharField(max_length=200)
    input_tokens = models.PositiveIntegerField(default=0)  # cached ones included
    output_tokens = models.PositiveIntegerField(default=0)
    # Input tokens read from the provider's prompt cache: much cheaper, so they weigh less.
    cached_tokens = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.model}: {self.input_tokens}+{self.output_tokens}"


class AgentUpload(models.Model):
    """A file dropped into the chat, kept until a card turns it into an image or document.

    ``manage.py wagtail_agent_cleanup`` removes uploads after a day, except those a waiting card uses.
    """

    class Kind(models.TextChoices):
        IMAGE = "image", _("Image")
        DOCUMENT = "document", _("Document")

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    conversation = models.ForeignKey(
        Conversation, null=True, blank=True, on_delete=models.CASCADE, related_name="uploads"
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    file = models.FileField(upload_to="wagtail_agent/uploads/")
    name = models.CharField(max_length=255)
    size = models.PositiveIntegerField(default=0)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    # The image or document a confirmed card made from it.
    object_id = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"upload:{self.pk} {self.name}"

    def describe(self):
        size = f" {self.width}×{self.height}" if self.width else ""
        return f"upload:{self.pk} ({self.kind} “{self.name}”{size})"
