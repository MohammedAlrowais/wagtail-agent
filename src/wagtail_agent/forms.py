from django import forms
from django.contrib.auth import get_user_model
from django.core.validators import URLValidator
from django.utils.translation import gettext_lazy as _

from . import conf
from .models import AgentSettings
from .models import AuditEntry


class AgentSettingsForm(forms.ModelForm):
    api_key = forms.CharField(
        label=_("API key"),
        required=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        help_text=_("Paste the key from your provider's dashboard. Leave empty to keep the saved key."),
    )
    remove_key = forms.BooleanField(label=_("Remove the saved key"), required=False)

    class Meta:
        model = AgentSettings
        fields = ["enabled", "provider", "api_key", "model", "base_url", "daily_token_budget", "instructions"]
        widgets = {
            "model": forms.TextInput(attrs={"autocomplete": "off"}),
            "instructions": forms.Textarea(attrs={"rows": 5}),
        }

    def __init__(self, *args, fixed=(), config=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fixed = set(fixed)
        self.fields["base_url"].validators.append(URLValidator(schemes=["http", "https"]))
        self.saved_key = self.instance.api_key
        if self.saved_key:
            self.fields["api_key"].widget.attrs["placeholder"] = _("Saved key ending in …%(end)s") % {
                "end": self.saved_key[-4:]
            }
        else:
            del self.fields["remove_key"]
        options = conf.user_options()
        if "DAILY_TOKEN_BUDGET" in options:  # set in Django settings: shown, not editable
            self.fixed.add("daily_token_budget")
            field = self.fields["daily_token_budget"]
            field.disabled = True
            field.help_text = _("Set in the project's settings; change it there.")
            self.initial["daily_token_budget"] = options["DAILY_TOKEN_BUDGET"]
        else:
            self.fields["daily_token_budget"].widget.attrs["placeholder"] = "2000000"
        for name in fixed:  # set in Django settings or the environment: shown, not editable
            if name in self.fields:
                field = self.fields[name]
                field.disabled = True
                field.help_text = _("Set in the project's settings; change it there.")
                if config and name != "api_key":
                    # Show the value in use, not the one saved in the admin.
                    self.initial[name] = config[name]
                    if name == "provider" and config[name] not in dict(field.choices):
                        field.choices = [*field.choices, (config[name], config[name])]

    def clean_api_key(self):
        if self.cleaned_data.get("remove_key") or self.data.get("remove_key"):
            return ""
        return self.cleaned_data.get("api_key", "").strip() or self.saved_key

    def clean(self):
        cleaned = super().clean()
        # A field locked by the settings keeps what the admin had saved.
        for name in self.fixed - {"api_key"}:
            if name in self.fields:
                cleaned[name] = getattr(self.instance, name)
        if cleaned.get("provider") == AgentSettings.Provider.CUSTOM and not cleaned.get("base_url"):
            self.add_error("base_url", _("Enter the API address for an OpenAI-compatible provider."))
        return cleaned


class ActivityFilterForm(forms.Form):
    user = forms.ModelChoiceField(label=_("User"), queryset=get_user_model().objects.none(), required=False)
    tool = forms.ChoiceField(label=_("Tool"), required=False)
    kind = forms.ChoiceField(label=_("Kind"), required=False, choices=[("", _("All")), *AuditEntry.Kind.choices])
    date_from = forms.DateField(label=_("From"), required=False, widget=forms.DateInput(attrs={"type": "date"}))
    date_to = forms.DateField(label=_("To"), required=False, widget=forms.DateInput(attrs={"type": "date"}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user_ids = AuditEntry.objects.values_list("user_id", flat=True).distinct()
        self.fields["user"].queryset = get_user_model().objects.filter(pk__in=user_ids)
        tools = AuditEntry.objects.order_by("tool").values_list("tool", flat=True).distinct()
        self.fields["tool"].choices = [("", _("All")), *[(t, t) for t in tools]]

    def filter(self, entries):
        if not self.is_bound:
            return entries
        self.is_valid()  # a field that isn't valid is left out of cleaned_data and shows its error
        data = self.cleaned_data
        if data.get("user"):
            entries = entries.filter(user=data["user"])
        if data.get("tool"):
            entries = entries.filter(tool=data["tool"])
        if data.get("kind"):
            entries = entries.filter(kind=data["kind"])
        if data.get("date_from"):
            entries = entries.filter(created_at__date__gte=data["date_from"])
        if data.get("date_to"):
            entries = entries.filter(created_at__date__lte=data["date_to"])
        return entries
