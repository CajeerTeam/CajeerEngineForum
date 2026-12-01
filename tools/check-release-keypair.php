#!/usr/bin/env php
<?php

declare(strict_types=1);

// Read from the environment, never command-line arguments or stdout.
try {
    if (!extension_loaded('sodium')) {
        throw new RuntimeException('ext-sodium is required');
    }
    $secret = base64_decode(trim((string) getenv('RELEASE_SECRET_B64')), true);
    $public = base64_decode(trim((string) getenv('RELEASE_PUBLIC_B64')), true);
    if (!is_string($secret) || strlen($secret) !== SODIUM_CRYPTO_SIGN_SECRETKEYBYTES) {
        throw new RuntimeException('Missing or invalid FORUM_RELEASE_SIGNING_KEY_B64 secret (64-byte Ed25519 secret key)');
    }
    if (!is_string($public) || strlen($public) !== SODIUM_CRYPTO_SIGN_PUBLICKEYBYTES) {
        throw new RuntimeException('Missing or invalid FORUM_RELEASE_TRUSTED_PUBLIC_KEY_B64 variable (32-byte Ed25519 public key)');
    }
    // Reconstruct from the seed as well: a malformed secret may contain a different
    // public half, and merely extracting that half would not prove key ownership.
    $derived = sodium_crypto_sign_seed_keypair(substr($secret, 0, SODIUM_CRYPTO_SIGN_SEEDBYTES));
    if (!hash_equals(sodium_crypto_sign_secretkey($derived), $secret)
        || !hash_equals(sodium_crypto_sign_publickey($derived), $public)) {
        throw new RuntimeException('Publisher signing key does not match the independently trusted public key');
    }
    echo 'PASS publisher Ed25519 keypair; public key fingerprint: ', hash('sha256', $public), PHP_EOL;
} catch (Throwable $e) {
    fwrite(STDERR, 'Publisher key preflight failed: ' . $e->getMessage() . PHP_EOL);
    exit(1);
} finally {
    if (isset($secret) && is_string($secret)) { sodium_memzero($secret); }
    if (isset($derived)) { sodium_memzero($derived); }
}
