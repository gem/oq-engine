/*
 Copyright (C) 2015-2026 GEM Foundation

 This program is free software: you can redistribute it and/or modify
 it under the terms of the GNU Affero General Public License as
 published by the Free Software Foundation, either version 3 of the
 License, or (at your option) any later version.

 This program is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 GNU Affero General Public License for more details.

 You should have received a copy of the GNU Affero General Public License
 along with this program.  If not, see <https://www.gnu.org/licenses/agpl.html>.
 */
window.initAeloForm = function() {
    // NOTE: avoiding to call it DEFAULT_SITE_CLASS to avoid confusion with the 'default' one
    const PRESELECTED_SITE_CLASS = 'BC';
    let submitting = false;

    // Check enabled required fields. For predefined site classes,
    // Vs30 is supplied automatically, so its disabled input is ignored.
    function update_submit_button() {
        const asce_version = $('#asce_version').val();
        const site_class = $('#site_class').val();
        const site_classes = window.AELO.site_classes[asce_version];
        const inputs_complete = $('#aelo_run_form [required]:enabled')
            .get().every(input => input.value.trim() !== '');
        const disabled = submitting || !site_classes ||
            !site_classes[site_class] || !inputs_complete;
        $('#submit_aelo_calc').prop('disabled', disabled);
        return !disabled;
    }

    var vs30_original_placeholder = $('input#vs30').attr('placeholder');
    $('select#site_class').on('change', function() {
        const site_class = $(this).val();
        const input_vs30 = $('input#vs30');
        const asce_version = $("#asce_version").val();
        if (!site_class) return;
        if (site_class === 'custom') {
            input_vs30.prop('disabled', false);
            input_vs30.val('');
            input_vs30.attr('placeholder', vs30_original_placeholder);
        } else {
            input_vs30.prop('disabled', true);
            if (site_class === 'default') {
                input_vs30.val('');
                input_vs30.attr('placeholder', '');
            } else {
                input_vs30.val(window.AELO.site_classes[asce_version][site_class]['vs30']);
                input_vs30.attr('placeholder', vs30_original_placeholder);
                check_vs30_below_200();
            }
        }
    });

    $('#asce_version').on('change', function() {
        const asce_version = $(this).val();
        const site_class_select = $('select#site_class');
        const input_vs30 = $('input#vs30');
        const loading_error = window.AELO.site_classes_error;

        site_class_select.empty();
        $('#aelo_site_classes_status').text(loading_error);

        if (!asce_version || !window.AELO.site_classes[asce_version]) {
            // Lock the dropdowns until a version and its classes are ready.
            let placeholder = '-- 2. Select ASCE standards first --';
            if (loading_error) {
                placeholder = '-- Site classes unavailable --';
            } else if (asce_version) {
                placeholder = '-- Loading site classes... --';
            }
            site_class_select.prop('disabled', true);
            site_class_select.append($('<option>', {
                value: '',
                text: placeholder,
                selected: true,
                disabled: true
            }));
            input_vs30.val('').prop('disabled', true);
            return;
        }

        // Otherwise, enable Site Class and show its own placeholder
        site_class_select.prop('disabled', false);

        if (asce_version === 'ASCE7-16') {
            site_class_select.append($('<option>', {
                value: PRESELECTED_SITE_CLASS,
                text: window.AELO.site_classes[asce_version][PRESELECTED_SITE_CLASS]['display_name']}));
        } else if (asce_version === 'ASCE7-22') {
            for (const site_class of Object.keys(window.AELO.site_classes[asce_version])) {
                site_class_select.append(
                    $("<option>", {
                        value: site_class,
                        text: window.AELO.site_classes[asce_version][site_class]['display_name']
                    })
                );
            }
        }
        site_class_select.val(PRESELECTED_SITE_CLASS).change();
    });

    const vs30_below_200_warning = `
    The Vs30 is less than 200 m/s. Some ground motion models are poorly
    constrained at this Vs30. In accordance with an ASCE 7-22
    supplement currently being proposed, it is recommended that the
    ground-motion spectra from this very low Vs30 be floored by those
    for Site Class D. In lieu of this conservative flooring, a
    site-specific hazard and site response could be warranted.`;
    function check_vs30_below_200() {
        let value = parseFloat($("input#vs30").val());
        if (value >= 200 || isNaN(value)) {
            return;
        }
        showNotificationModal("WARNING", vs30_below_200_warning);
    }

    let typingTimer = null;
    const DONE_TYPING_DELAY = 600;  // ms
    $("input#vs30").on("input", function () {
        clearTimeout(typingTimer);
        // Start a new timer; validation happens only after user stops typing
        typingTimer = setTimeout(check_vs30_below_200, DONE_TYPING_DELAY);
    });

    $("#aelo_run_form").submit(function (event) {
        event.preventDefault();
        const site_class = $('select#site_class').val();
        const asce_version = $("#asce_version").val();
        const site_classes = window.AELO.site_classes[asce_version];
        // Disabled required fields do not prevent submission while loading.
        if (!site_classes || !site_classes[site_class]) {
            $('#aelo_site_classes_status').text(
                window.AELO.site_classes_error ||
                'Site classes are still loading. Please wait.');
            return;
        }
        if (!update_submit_button()) {
            return;
        }
        submitting = true;
        update_submit_button();
        $('.submit_aelo_calc_waiting').show();
        $('.submit_aelo_calc_waiting').html(
            '<img src="' + gem_static_url + 'img/spinner.gif" ' +
            'class="loading-spinner" /> Processing...');
        var vs30;
        if (site_class === 'custom') {
            vs30 = $("input#vs30").val();
        } else {
            vs30 = site_classes[site_class]['vs30'];
            if (Array.isArray(vs30)) { // the default site class has 3 Vs30 values
                vs30 = vs30.join(' ');
            } else {
                vs30 = vs30.toString();
            }
        }
        var formData = {
            lon: $("#lon").val(),
            lat: $("#lat").val(),
            site_name: $("#site_name").val(),
            asce_version: asce_version,
            site_class: site_class,
            vs30: vs30
        };
        $.ajax({
            type: "POST",
            url: gem_oq_server_url + "/v1/calc/aelo_run",
            data: formData,
            dataType: "json",
            encode: true,
        }).done(function (data) {
            // console.log(data);
        }).fail(function (data) {
            var resp = {};
            try {
                resp = JSON.parse(data.responseText) || {};
            } catch (error) {
                // A proxy may return HTML instead of API JSON.
            }
            if (Array.isArray(resp.invalid_inputs)) {
                for (var i = 0; i < resp.invalid_inputs.length; i++) {
                    var input_id = resp.invalid_inputs[i];
                    $("#aelo_run_form #" + input_id).css(
                        "background-color", "#F2DEDE");
                }
            }
            var err_msg = resp.error_msg ||
                'AELO request failed (HTTP ' + data.status + ').';
            diaerror.show_text(false, "Error", err_msg);
        }).always(function () {
            submitting = false;
            update_submit_button();
            $('.submit_aelo_calc_waiting').hide();
        });
    });

    $("#aelo_run_form input").click(function() {
        $(this).css("background-color", "white");
    });
    $('#aelo_run_form').on('input change', 'input, select', function() {
        update_submit_button();
    });
    update_submit_button();
}
