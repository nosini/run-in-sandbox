//=============================================================================
// SandboxGameSaveSlots.js -- part of sandbox-game (AGPL-3.0-or-later)
//=============================================================================
/*:
 * @plugindesc 500 save slots instead of the game's own number, if fewer.
 * @author sandbox-game
 *
 * @help Added to the game's plugin list by sandbox-game when its preferences
 * ask for more save slots (save_slots=1), and taken out again when they do
 * not. Listed last, so it wins over a plugin of the game's that sets the
 * number too. Works with RPG Maker MV and MZ.
 */
/*:ja
 * @plugindesc セーブファイル数を500にします。
 * @author sandbox-game
 */
(function () {
    "use strict";
    if (typeof DataManager === "undefined") {
        return;     // not RPG Maker MV or MZ
    }
    var SLOTS = 500;

    // Never fewer than the game's own: a plugin of its may ask for more.
    var maxSavefiles = DataManager.maxSavefiles;
    DataManager.maxSavefiles = function () {
        return Math.max(SLOTS, maxSavefiles.apply(this, arguments) || 0);
    };

    // MV reads and parses the global save info anew, checking each slot's
    // file, for every slot the save screen draws; with 500 of them that
    // stalls the screen. Kept until a save is written or removed, and handed
    // out as a copy, since MV fills in the list it gets before saving it. MZ
    // keeps it itself and has no isThisGameFile.
    if (typeof DataManager.isThisGameFile === "function"
            && typeof DataManager.loadGlobalInfo === "function"
            && typeof DataManager.saveGlobalInfo === "function") {
        var loadGlobalInfo = DataManager.loadGlobalInfo;
        var saveGlobalInfo = DataManager.saveGlobalInfo;
        var cached = null;
        DataManager.loadGlobalInfo = function () {
            if (!cached) {
                cached = loadGlobalInfo.apply(this, arguments);
            }
            return Array.isArray(cached) ? cached.slice() : cached;
        };
        DataManager.saveGlobalInfo = function () {
            cached = null;
            return saveGlobalInfo.apply(this, arguments);
        };
        if (typeof StorageManager !== "undefined") {
            ["save", "remove"].forEach(function (name) {
                var original = StorageManager[name];
                if (typeof original === "function") {
                    StorageManager[name] = function () {
                        cached = null;
                        return original.apply(this, arguments);
                    };
                }
            });
        }
    }
})();
