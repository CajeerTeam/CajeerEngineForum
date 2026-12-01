<?php

declare(strict_types=1);
namespace CajeerEngine\Release;

use CajeerEngine\Update\OperationFiles as F;

/** Persist the exact authenticated manifest, never the updater's enriched planning copy. */
final class InstalledReleaseManifest
{
    /** Caller must have independently verified the package signature and approved digest. */
    public static function publish(string $root, string $package, string $digest, bool $legacy = false): void
    {
        if (!preg_match('/^[a-f0-9]{64}$/D', $digest) || !hash_equals($digest, F::hash($package))) {
            throw new \RuntimeException('Approved release digest changed');
        }
        $zip = new \PharData($package);
        $entry = 'cajeerengine/release-manifest.json';
        if (!isset($zip[$entry]) || $zip[$entry]->getSize() > 16 * 1024 * 1024) {
            throw new \RuntimeException('Missing or oversized signed manifest');
        }
        $bytes = $zip[$entry]->getContent();
        $manifest = json_decode($bytes, true, 512, JSON_THROW_ON_ERROR);
        if (($manifest['edition'] ?? null) !== 'forum' || ($manifest['mode'] ?? null) !== 'dist'
            || !is_array($manifest['checksums'] ?? null) || !isset($manifest['checksums']['release.json'])) {
            throw new \RuntimeException('Invalid signed manifest identity');
        }
        $path = F::path($root, 'release-manifest.json');
        if ($legacy) {
            // Old 1.5.x updaters copied upgrade_compatibility from signed
            // release.json into their planning manifest and persisted that copy.
            // Accept only this exact deterministic enrichment, not arbitrary drift.
            $release = json_decode($zip['cajeerengine/release.json']->getContent(), true, 512, JSON_THROW_ON_ERROR);
            $enriched = $manifest;
            if (isset($release['upgrade_compatibility'])) {
                $enriched['upgrade_compatibility'] = $release['upgrade_compatibility'];
            }
            $installed = F::read($path);
            if ($installed !== $manifest && $installed !== $enriched) {
                throw new \RuntimeException('Installed manifest differs from approved release');
            }
        }
        // Never normalize a manifest over modified or incomplete installed code.
        foreach ($manifest['checksums'] as $relative => $hash) {
            if (in_array($relative, ReleaseFilePolicy::KEEP, true)) continue;
            if (!is_string($hash) || !hash_equals($hash, F::hash(F::path($root, $relative)))) {
                throw new \RuntimeException('Installed release file mismatch: '.$relative);
            }
        }
        F::write($path, $bytes, 0644);
    }
}
