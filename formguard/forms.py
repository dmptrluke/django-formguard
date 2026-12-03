"""Integrate the guard check pipeline with Django form construction and validation."""

import logging

from django.core.exceptions import ImproperlyConfigured
from django.utils.safestring import mark_safe

from formguard.checks import resolve_checks, run_checks
from formguard.conf import get_config
from formguard.signals import guard_checked, guard_failed

__all__ = ['GuardedFormMixin']

logger = logging.getLogger('formguard')


class GuardedFormMixin:
    """Aggregate fields and media from all configured checks, and run them during validation."""

    guard_checks = None
    guard_check_options = None

    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop('request', None)
        self.guard_results = []
        self.guard_failures = []
        self._guard_checks_run = False

        super().__init__(*args, **kwargs)

        if self.guard_checks is not None:
            self._checks = resolve_checks(self.guard_checks, self.guard_check_options)
        else:
            self._checks = resolve_checks(get_config('CHECKS'), self.guard_check_options)
        field_owners = {}

        for check in self._checks:
            check._bind(self)
            for name, field in check.get_fields().items():
                if name in field_owners:
                    raise ImproperlyConfigured(
                        f"Check {check.__class__.__name__} adds field '{name}' "
                        f'which is already added by {field_owners[name]}.'
                    )
                if name in self.fields:
                    raise ImproperlyConfigured(
                        f"Check {check.__class__.__name__} adds field '{name}' "
                        f'which conflicts with an existing form field.'
                    )
                field_owners[name] = check.__class__.__name__
                self.fields[name] = field

        self._guard_field_names = tuple(field_owners)

    def is_valid(self):
        """Run guards only after Django validation succeeds, adding non-field errors on failure."""
        valid = super().is_valid()
        if valid:
            self._run_guard_checks()
            valid = not self.guard_failures
        return valid

    def _run_guard_checks(self):
        """Run the pipeline once per form instance and publish its results."""
        if self._guard_checks_run:
            return

        if self.request is None:
            raise ImproperlyConfigured('GuardedFormMixin requires request=request in the form constructor.')

        # Mark the run before invoking checks or signals, which may have side effects.
        self._guard_checks_run = True
        self.guard_results = run_checks(self)
        self.guard_failures = [r for r in self.guard_results if not r.passed]

        for failure in self.guard_failures:
            self.add_error(None, failure.check.message)

        if self.guard_failures:
            addr = self.request.META.get('REMOTE_ADDR', 'unknown')
            reasons = ', '.join(str(r) for r in self.guard_failures)
            logger.warning('formguard triggered from %s: %s', addr, reasons)
            guard_failed.send(
                sender=self.__class__,
                request=self.request,
                form=self,
                results=self.guard_results,
            )

        guard_checked.send(
            sender=self.__class__,
            request=self.request,
            form=self,
            results=self.guard_results,
        )

    @property
    def guard_fields(self):
        """Render the guard fields installed on this form, in declaration order."""
        return mark_safe('\n'.join(str(self[name]) for name in self._guard_field_names))  # noqa: S308

    @property
    def media(self):
        base = super().media
        for check in self._checks:
            base += check.get_media()
        return base
