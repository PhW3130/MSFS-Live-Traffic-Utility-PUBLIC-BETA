<?php
/**
 * Shared MSFS control state for the authenticated admin console and desktop clients.
 *
 * The stable ICAO-hex ignore list is persistent. Clear/restart is represented by
 * a monotonically increasing generation plus its issue time so online clients
 * can apply it once and ignore stale commands after a long offline period.
 */

function ltu_controls_store_path() {
    return defined('LTU_CONTROLS') ? LTU_CONTROLS : __DIR__ . '/ltu_controls.json';
}

function ltu_controls_normalize_hex($value) {
    if (!is_scalar($value)) return '';
    $hex = strtoupper(trim((string)$value));
    return preg_match('/^[A-F0-9]{1,16}$/D', $hex) ? $hex : '';
}

function ltu_controls_default_state() {
    return array(
        'revision' => 0,
        'ignored_hex' => array(),
        'clear_generation' => 0,
        'clear_issued_at' => 0,
    );
}

function ltu_controls_normalize_state($state) {
    $normalized = ltu_controls_default_state();
    if (!is_array($state)) return $normalized;

    foreach (array('revision', 'clear_generation', 'clear_issued_at') as $key) {
        if (isset($state[$key]) && is_numeric($state[$key])) {
            $normalized[$key] = max(0, intval($state[$key]));
        }
    }
    if (isset($state['ignored_hex']) && is_array($state['ignored_hex'])) {
        $hexes = array();
        foreach ($state['ignored_hex'] as $value) {
            $hex = ltu_controls_normalize_hex($value);
            if ($hex !== '') $hexes[$hex] = true;
        }
        $normalized['ignored_hex'] = array_keys($hexes);
        sort($normalized['ignored_hex'], SORT_STRING);
    }
    return $normalized;
}

/** Returns null on I/O or malformed-state errors instead of hiding a bad store. */
function ltu_controls_load($file = null) {
    if ($file === null) $file = ltu_controls_store_path();
    if (!is_file($file)) return ltu_controls_default_state();
    $fp = @fopen($file, 'rb');
    if (!$fp) return null;
    if (!flock($fp, LOCK_SH)) {
        fclose($fp);
        return null;
    }
    $raw = stream_get_contents($fp);
    flock($fp, LOCK_UN);
    fclose($fp);
    if ($raw === false) return null;
    $decoded = json_decode($raw, true);
    if (!is_array($decoded) || json_last_error() !== JSON_ERROR_NONE) {
        error_log('[LTU] Shared controls file is invalid; refusing to replace it.');
        return null;
    }
    return ltu_controls_normalize_state($decoded);
}

/** File-locked mutation. Returns the normalized state or null on failure. */
function ltu_controls_update($command, $hex = '', $file = null, $now = null) {
    if ($file === null) $file = ltu_controls_store_path();
    if ($now === null) $now = time();
    $command = is_scalar($command) ? (string)$command : '';
    if (!in_array($command, array('ignore_add', 'ignore_remove', 'clear_restart'), true)) {
        return null;
    }
    if ($command === 'ignore_add' || $command === 'ignore_remove') {
        $hex = ltu_controls_normalize_hex($hex);
        if ($hex === '') return null;
    } else {
        $hex = '';
    }

    $fp = @fopen($file, 'c+b');
    if (!$fp) return null;
    @chmod($file, 0600);
    if (!flock($fp, LOCK_EX)) {
        fclose($fp);
        return null;
    }
    $raw = stream_get_contents($fp);
    if ($raw === false) {
        flock($fp, LOCK_UN);
        fclose($fp);
        return null;
    }
    if ($raw === '') {
        $state = ltu_controls_default_state();
    } else {
        $decoded = json_decode($raw, true);
        if (!is_array($decoded) || json_last_error() !== JSON_ERROR_NONE) {
            error_log('[LTU] Shared controls file is invalid; refusing to replace it.');
            flock($fp, LOCK_UN);
            fclose($fp);
            return null;
        }
        $state = ltu_controls_normalize_state($decoded);
    }

    $changed = false;
    if ($command === 'ignore_add'
        && !in_array($hex, $state['ignored_hex'], true)) {
        $state['ignored_hex'][] = $hex;
        sort($state['ignored_hex'], SORT_STRING);
        $changed = true;
    } elseif ($command === 'ignore_remove'
              && in_array($hex, $state['ignored_hex'], true)) {
        $state['ignored_hex'] = array_values(array_diff($state['ignored_hex'], array($hex)));
        $changed = true;
    } elseif ($command === 'clear_restart') {
        $state['clear_generation']++;
        $state['clear_issued_at'] = max(0, intval($now));
        $changed = true;
    }

    if ($changed) {
        $state['revision']++;
        $encoded = json_encode($state);
        $written = ($encoded !== false && ftruncate($fp, 0) && rewind($fp)
                    && fwrite($fp, $encoded) === strlen($encoded) && fflush($fp));
    } else {
        $written = true;
    }
    flock($fp, LOCK_UN);
    fclose($fp);
    return $written ? $state : null;
}
