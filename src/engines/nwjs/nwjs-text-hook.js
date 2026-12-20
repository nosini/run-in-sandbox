//=============================================================================
// SandboxGameTextHook.js -- part of sandbox-game (AGPL-3.0-or-later)
//=============================================================================
/*:
 * @plugindesc Copies each message and its choices to the clipboard.
 * @author sandbox-game
 *
 * @help Added to the game's plugin list by sandbox-game when its preferences
 * ask for it (text_hook=1), and taken out again when they do not. Each
 * message is copied as it opens, with the speaker's name on a line of its
 * own (MZ) and any choices below it, for a translation tool or dictionary
 * watching the clipboard. Variables and names are filled in as the game
 * shows them; colours, icons and other drawing codes are left out. Works with
 * RPG Maker MV and MZ.
 */
(function () {
    "use strict";
    if (typeof Window_Message === "undefined" || typeof Window_ChoiceList === "undefined") {
        return;     // not RPG Maker MV or MZ
    }
    var clipboard = null;
    try {
        clipboard = nw.Clipboard.get();
    } catch (e) {
        // Not NW.js, or Node switched off: the web clipboard below.
    }
    var last = "";

    function copy(text) {
        text = text.replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
        if (!text || text === last) {
            return;
        }
        last = text;
        try {
            if (clipboard) {
                clipboard.set(text, "text");
            } else if (navigator.clipboard) {
                navigator.clipboard.writeText(text).catch(function () {});
            }
        } catch (e) {
            // A clipboard that is not there is no reason to stop the game.
        }
    }

    // The window's own handling fills in \V[n], \N[n], \P[n], \G and \\; what
    // remains are drawing codes such as \C[n], \I[n], \{ and \|, each with
    // one [argument] or <argument> at most. Text in <> after a code that
    // already had its [] is the message's. As RPG Maker reads them, an escape
    // before anything else is no code: what follows it, a line break say, is
    // shown.
    function strip(text) {
        return String(text || "")
            .replace(/\x1b[A-Za-z]+(?:\[[^\]]*\]|<[^>]*>)?/g, "")
            .replace(/\x1b[$.|^!><{}\\]?/g, "");
    }

    function plain(window, text) {
        return strip(window.convertEscapeCharacters(String(text || "")));
    }

    function choices(window) {
        return $gameMessage.choices().map(function (choice) {
            return plain(window, choice);
        }).join("\n");
    }

    // Copied once the window has started the message: its text is then
    // converted as the game shows it, by the game's own call, which message
    // plugins may expect to happen once and only there.
    var startMessage = Window_Message.prototype.startMessage;
    Window_Message.prototype.startMessage = function () {
        var result = startMessage.apply(this, arguments);
        try {
            var text = this._textState && typeof this._textState.text === "string"
                ? strip(this._textState.text) : plain(this, $gameMessage.allText());
            var speaker = typeof $gameMessage.speakerName === "function"
                ? plain(this, $gameMessage.speakerName()) : "";
            if (speaker) {
                text = speaker + "\n" + text;
            }
            if ($gameMessage.isChoice()) {
                text += "\n\n" + choices(this);
            }
            copy(text);
        } catch (e) {
            // Whatever the game changed, the message still shows.
        }
        return result;
    };

    // Choices with no message before them; with one, they went along with it.
    var startChoices = Window_ChoiceList.prototype.start;
    Window_ChoiceList.prototype.start = function () {
        try {
            if (!$gameMessage.hasText()) {
                copy(choices(this));
            }
        } catch (e) {
            // As above.
        }
        return startChoices.apply(this, arguments);
    };
})();
