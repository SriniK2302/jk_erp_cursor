from django import forms

from config.models import ChartOfAccount

from .models import BankPostingRule, BankTransactionSourceOb, Fb, SourceBankCashAc


class BankTransactionSourceObForm(forms.ModelForm):
    class Meta:
        model = BankTransactionSourceOb
        fields = ["source_ac", "ym", "ob_debit", "ob_credit"]
        widgets = {
            "source_ac": forms.Select(attrs={"class": "input-compact"}),
            "ym": forms.TextInput(attrs={"class": "input-compact", "maxlength": 5, "placeholder": "MYYMM"}),
            "ob_debit": forms.NumberInput(attrs={"class": "input-compact", "step": "0.01"}),
            "ob_credit": forms.NumberInput(attrs={"class": "input-compact", "step": "0.01"}),
        }

    def clean_ym(self):
        ym = (self.cleaned_data.get("ym") or "").strip().upper()
        if len(ym) != 5 or ym[0] != "M" or not ym[1:].isdigit():
            raise forms.ValidationError("YM must be in format MYYMM, e.g. M2601.")
        return ym

class SourceBankCashAcForm(forms.ModelForm):
    class Meta:
        model = SourceBankCashAc
        fields = ["source_ac", "bank_name", "account_type", "fb_code"]
        widgets = {
            "source_ac": forms.TextInput(attrs={"class": "input-compact", "maxlength": 15}),
            "bank_name": forms.TextInput(attrs={"class": "input-compact", "maxlength": 50}),
            "account_type": forms.Select(attrs={"class": "input-compact"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        codes = list(Fb.objects.order_by("fb_code").values_list("fb_code", "fb_desc"))
        choices = [("", "— Select FB —")] + [
            (code, f"{code} — {desc}" if desc else code) for code, desc in codes
        ]
        self.fields["fb_code"] = forms.ChoiceField(
            choices=choices,
            widget=forms.Select(attrs={"class": "input-compact"}),
            required=True,
        )


class FbForm(forms.ModelForm):
    class Meta:
        model = Fb
        fields = ["fb_code", "fb_desc", "entity"]
        widgets = {
            "fb_code": forms.TextInput(attrs={"class": "input-compact", "maxlength": 20}),
            "fb_desc": forms.TextInput(attrs={"class": "input-compact", "maxlength": 255}),
            "entity": forms.TextInput(attrs={"class": "input-compact", "maxlength": 100}),
        }


class BankPostingRuleForm(forms.ModelForm):
    account = forms.ModelChoiceField(
        ChartOfAccount.objects.order_by("account_name"),
        to_field_name="account_code",
        required=False,
        empty_label="— none —",
    )

    class Meta:
        model = BankPostingRule
        fields = ["applies_to", "narration_text", "amount_from", "account", "debit_only", "comes_first", "cross_posting", "remark"]
        labels = {"narration_text": "Narration has", "amount_from": "Amount from", "cross_posting": "Cross posting", "debit_only": "Debit only", "comes_first": "Comes first"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].label_from_instance = lambda account: account.account_name
        if self.instance.account_id:
            self.initial["account"] = self.instance.account_id

    def clean_narration_text(self):
        text = self.cleaned_data["narration_text"].strip()
        rule = BankPostingRule(narration_text=text)
        if len(rule.key) < (3 if rule.is_abbreviation else 4):
            raise forms.ValidationError("Give at least 4 letters or digits.")
        return text

    def clean_amount_from(self):
        amount = self.cleaned_data["amount_from"] or 0
        if amount < 0:
            raise forms.ValidationError("Give the amount without a sign.")
        return amount

    def clean(self):
        data = super().clean()
        if data.get("applies_to") == BankPostingRule.AppliesTo.OWN and data.get("cross_posting") and not data.get("account"):
            self.add_error("account", "Choose the MSJNK account for this cross posting.")
        return data
