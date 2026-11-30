<?php

declare(strict_types=1);
namespace CajeerEngine\Database;

use PDOException;
use Throwable;

final class DatabaseUnavailable extends \RuntimeException
{
    /** Classify availability failures, not ordinary SQL or transaction conflicts. */
    public static function causedBy(Throwable $error): bool
    {
        if ($error instanceof self) {
            return true;
        }
        if (!$error instanceof PDOException) {
            return false;
        }
        $state = strtoupper((string) ($error->errorInfo[0] ?? $error->getCode()));
        if (str_starts_with($state, '08') || in_array($state, ['57P01', '57P02', '57P03', '53300'], true)) {
            return true;
        }
        $native = (int) ($error->errorInfo[1] ?? 0);
        if ($state === 'HY000' && in_array($native, [2006, 2013, 2055], true)) {
            return true;
        }
        // pdo_pgsql sometimes reports libpq transport errors as HY000/7.
        // Native code 7 alone is not sufficient (SQLite also uses that code).
        if ($state !== 'HY000' || $native !== 7) {
            return false;
        }
        $message = (string) ($error->errorInfo[2] ?? '') . "\n" . $error->getMessage();
        return preg_match('/terminating connection due to administrator command|server closed the connection unexpectedly|no connection to the server|connection (?:is )?(?:lost|closed)|SSL connection has been closed unexpectedly/i', $message) === 1;
    }
}
