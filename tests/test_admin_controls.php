<?php
require_once __DIR__ . '/../proxy/admin_controls.php';

$errors = array();
function check_controls($condition, $message) {
    global $errors;
    if ($condition) {
        echo "  [OK] $message\n";
    } else {
        echo "  [FAIL] $message\n";
        $errors[] = $message;
    }
}

$file = tempnam(sys_get_temp_dir(), 'ltu-controls-');
@unlink($file);
$empty = ltu_controls_load($file);
check_controls($empty === ltu_controls_default_state(),
               'Fehlender Store startet mit leerem Zustand');

$invalid_hex = ltu_controls_update('ignore_add', 'not-hex', $file, 1000);
check_controls($invalid_hex === null && !is_file($file),
               'Ungültige Hex-Kennung wird abgewiesen');

$first = ltu_controls_update('ignore_add', 'abc123', $file, 1000);
check_controls($first !== null && $first['revision'] === 1
    && $first['ignored_hex'] === array('ABC123'),
    'Flugzeug wird normalisiert und dauerhaft hinzugefügt');
$duplicate = ltu_controls_update('ignore_add', 'ABC123', $file, 1001);
check_controls($duplicate !== null && $duplicate['revision'] === 1
    && $duplicate['ignored_hex'] === array('ABC123'),
    'Doppelter Ausschluss erzeugt keine unnötige Revision');

$second = ltu_controls_update('ignore_add', '3c6444', $file, 1002);
check_controls($second !== null && $second['revision'] === 2
    && $second['ignored_hex'] === array('3C6444', 'ABC123'),
    'Ausschlussliste bleibt eindeutig und sortiert');
$removed = ltu_controls_update('ignore_remove', 'abc123', $file, 1003);
check_controls($removed !== null && $removed['revision'] === 3
    && $removed['ignored_hex'] === array('3C6444'),
    'Ausschluss lässt sich gezielt entfernen');

$clear = ltu_controls_update('clear_restart', '', $file, 12345);
check_controls($clear !== null && $clear['revision'] === 4
    && $clear['clear_generation'] === 1 && $clear['clear_issued_at'] === 12345
    && $clear['ignored_hex'] === array('3C6444'),
    'Clear/Restart wird als neue, eigenständige Generation veröffentlicht');
$clear_again = ltu_controls_update('clear_restart', '', $file, 12350);
check_controls($clear_again !== null && $clear_again['clear_generation'] === 2
    && $clear_again['revision'] === 5,
    'Wiederholter Clear/Restart erhält eine neue Generation');
check_controls(ltu_controls_load($file) === $clear_again,
               'Aktueller Zustand wird aus dem Store wieder geladen');
check_controls(ltu_controls_update('unknown', '', $file, 12351) === null,
               'Unbekannte Mutation wird abgewiesen');

$corrupt = tempnam(sys_get_temp_dir(), 'ltu-controls-corrupt-');
file_put_contents($corrupt, '{broken');
check_controls(ltu_controls_load($corrupt) === null
    && ltu_controls_update('clear_restart', '', $corrupt, 12352) === null
    && file_get_contents($corrupt) === '{broken',
    'Beschädigter Store wird gemeldet und nicht stillschweigend überschrieben');

@unlink($file);
@unlink($corrupt);
if ($errors) exit(1);
echo "Admin-control PHP checks passed\n";
