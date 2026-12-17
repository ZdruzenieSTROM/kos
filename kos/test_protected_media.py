from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import now

from .models import Game, Puzzle, Team, Year


class ProtectedMediaTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.media_root = Path(temporary.name) / 'media'
        self.enterContext(override_settings(MEDIA_ROOT=self.media_root))

        self.filename = 'round one/šifra #1?%.pdf'
        self.media_path = self.media_root / self.filename
        self.media_path.parent.mkdir(parents=True)
        self.media_path.write_bytes(b'%PDF-fixture')

        date = now()
        year = Year.objects.create(
            name='Private archive',
            start=date - timedelta(days=2),
            end=date - timedelta(days=1),
            registration_deadline=date - timedelta(days=3),
            is_public=False,
            solutions_public=True,
        )
        game = Game.objects.create(year=year, name='Test game')
        puzzle = Puzzle.objects.create(
            game=game, file=self.filename, pdf_solution=self.filename,
            level=1, skip_allowed_after=timedelta(0),
        )
        self.urls = (
            reverse('kos:puzzle', args=[puzzle.pk]),
            reverse('kos:puzzle-solution', args=[puzzle.pk]),
        )
        self.team_user = get_user_model().objects.create_user('media-team')
        Team.objects.create(game=game, user=self.team_user, name='Test team')

    def test_streams_media_by_default(self):
        self.client.force_login(self.team_user)
        for url in self.urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.streaming)
                self.assertNotIn('X-Accel-Redirect', response)
                self.assertEqual(b''.join(response.streaming_content), b'%PDF-fixture')

    @override_settings(MEDIA_X_ACCEL_REDIRECT_PREFIX='/_protected_media/')
    def test_offloads_authorized_media_without_opening_it(self):
        self.client.force_login(self.team_user)
        with patch.object(FileSystemStorage, '_open', side_effect=AssertionError('Opened media')):
            for url in self.urls:
                with self.subTest(url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.content, b'')
                    self.assertEqual(response['Content-Type'], 'application/pdf')
                    self.assertEqual(
                        response['Content-Disposition'],
                        "inline; filename*=utf-8''%C5%A1ifra%20%231%3F%25.pdf",
                    )
                    self.assertEqual(response['Cache-Control'], 'private, no-store')
                    self.assertEqual(
                        response['X-Accel-Redirect'],
                        '/_protected_media/round%20one/%C5%A1ifra%20%231%3F%25.pdf',
                    )

    @override_settings(MEDIA_X_ACCEL_REDIRECT_PREFIX='/_protected media')
    def test_offload_encodes_the_configured_prefix(self):
        self.client.force_login(self.team_user)
        response = self.client.get(self.urls[0])
        self.assertEqual(
            response['X-Accel-Redirect'],
            '/_protected%20media/round%20one/%C5%A1ifra%20%231%3F%25.pdf',
        )

    @override_settings(MEDIA_X_ACCEL_REDIRECT_PREFIX='/_protected_media/')
    def test_offload_requires_authorization(self):
        outsider = get_user_model().objects.create_user('media-outsider')
        for user, status in ((None, 302), (outsider, 403)):
            if user is not None:
                self.client.force_login(user)
            for url in self.urls:
                with self.subTest(url=url, status=status):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, status)
                    self.assertNotIn('X-Accel-Redirect', response)

    @override_settings(MEDIA_X_ACCEL_REDIRECT_PREFIX='/_protected_media/')
    def test_offload_returns_404_for_missing_files(self):
        self.client.force_login(self.team_user)
        self.media_path.unlink()
        for url in self.urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn('X-Accel-Redirect', response)

    @override_settings(MEDIA_X_ACCEL_REDIRECT_PREFIX='/_protected_media/')
    def test_offload_rejects_paths_outside_media_root(self):
        self.client.force_login(self.team_user)
        outside = self.media_root.parent / 'outside.pdf'
        self.media_path.rename(outside)
        self.media_path.symlink_to(outside)
        for url in self.urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn('X-Accel-Redirect', response)
