from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError


class StaffAuthenticationForm(AuthenticationForm):
    """Django's normal login form, but only active STAFF users may sign in."""

    error_messages = {
        **AuthenticationForm.error_messages,
        "not_staff": "This workspace is for staff accounts only.",
    }

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)  # rejects inactive users
        if not user.is_staff:
            raise ValidationError(self.error_messages["not_staff"], code="not_staff")


# ---------------------------------------------------------------------------
# Step 14C: deposit, withdrawal and transfer forms
#
# These forms only CHECK the input. The money is moved by account/services.py,
# which re-validates everything inside its own locked database transaction.
# ---------------------------------------------------------------------------

import re

from django import forms

from . import services
from .models import Account


class AccountChoiceField(forms.ModelChoiceField):
    """A select of real accounts. A tampered or deleted id fails with 'invalid_choice'."""

    def __init__(self, label, **kwargs):
        super().__init__(
            queryset=Account.objects.order_by("account_number"),
            label=label,
            empty_label="Select an account",
            error_messages={"required": "Select an account.",
                            "invalid_choice": "Select a valid account. That account does not exist."},
            widget=forms.Select(attrs={"data-account-select": ""}),
            **kwargs,
        )

    def label_from_instance(self, obj):
        return f"{obj.account_number} · {obj.name}"


class AmountField(forms.CharField):
    """Text input on purpose (no float parsing in the browser); services.validate_amount does the real check."""

    def __init__(self, **kwargs):
        super().__init__(
            label="Amount",
            max_length=20,
            error_messages={"required": "Enter an amount.",
                            "max_length": "Enter an amount with at most 20 characters."},
            widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off", "placeholder": "0.00",
                                          "spellcheck": "false", "data-amount": "",
                                          "aria-describedby": "id_amount-hint"}),
            **kwargs,
        )

    # Plain digits with an optional 1-2 digit fraction. Rejects "1e3", "1,000", "+5", " .5", "NaN", ...
    FORMAT = re.compile(r"^\d{1,10}(\.\d{1,2})?$")

    def clean(self, value):
        value = super().clean(value)
        if not self.FORMAT.match(value):
            raise forms.ValidationError(
                "Enter a positive amount with at most 2 decimal places, up to %(max)s.",
                code="invalid_amount", params={"max": f"{services.MAX_AMOUNT:,}"},
            )
        try:
            return services.validate_amount(value)  # the same Decimal rules the service enforces
        except services.InvalidAmountError:
            raise forms.ValidationError(
                "Enter a positive amount with at most 2 decimal places, up to %(max)s.",
                code="invalid_amount", params={"max": f"{services.MAX_AMOUNT:,}"},
            )


class OperationForm(forms.Form):
    token = forms.CharField(widget=forms.HiddenInput, max_length=400,
                            error_messages={"required": "This form is missing its security token."})

    def mark_invalid_fields(self):
        """aria-invalid on every field with an error, for screen readers and the red border style."""
        for name in self.errors:
            if name in self.fields and name != "token":
                attrs = self.fields[name].widget.attrs
                attrs["aria-invalid"] = "true"
                attrs["aria-describedby"] = f"{attrs.get('aria-describedby', '')} id_{name}-error".strip()


class DepositForm(OperationForm):
    account = AccountChoiceField("Account")
    amount = AmountField()


class WithdrawalForm(OperationForm):
    account = AccountChoiceField("Account")
    amount = AmountField()


class TransferForm(OperationForm):
    from_account = AccountChoiceField("From account (sender)")
    to_account = AccountChoiceField("To account (receiver)")
    amount = AmountField()
