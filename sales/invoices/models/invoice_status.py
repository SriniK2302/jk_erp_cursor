from django.db import models


class InvoiceStatus(models.TextChoices):
    """Invoice posting lifecycle: must be Authorised before GL."""

    FRESH = "fresh", "Fresh"
    AUTHORISED = "authorised", "Authorised"
    BOOKS = "books", "Not posted to GL"  # came from the earlier books: no journal entry of its own; can be posted from FY26 (Invoice.why_not_postable)
