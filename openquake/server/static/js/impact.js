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
window.initImpactForm = function() {
    function parse_ajax_error(xhr) {
        if (xhr.responseJSON) return xhr.responseJSON;
        try {
            return JSON.parse(xhr.responseText || '{}');
        } catch (e) {
            return {};
        }
    }

    function ajax_error_message(xhr, fallback) {
        const response = parse_ajax_error(xhr);
        return response.error_msg ||
            `${fallback} (HTTP ${xhr.status || 'unknown'})`;
    }

    function populateTrtSelector(selected_trt) {
        $('#trt').empty();
        var trts = $('#mosaic_model').find(':selected').data('value').split(',');
        $.each(trts, function(index, trt) {
            const option = $('<option>').val(trt).text(trt);
            option.prop('selected', !!selected_trt && trt == selected_trt);
            $('#trt').append(option);
        });
    }

    // each correlation dropdown offers the models of the kind of job
    // (data-scope shakemap or rupture): all the options are kept here
    const correlation_fields = ['within_event_correlation_model',
                                'between_event_correlation_model'];
    const all_correlation_options = {};
    correlation_fields.forEach(function (field) {
        all_correlation_options[field] = $('#' + field + ' option').clone();
    });

    // called when the page is loaded and when the approach changes; the
    // default model is selected if available, otherwise the first one
    function refresh_correlation_options() {
        const scope = use_shakemap() ? 'shakemap' : 'rupture';
        correlation_fields.forEach(function (field) {
            const select = $('#' + field);
            select.empty();
            all_correlation_options[field].each(function () {
                if ($(this).data('scope') === scope) {
                    select.append($(this).clone());
                }
            });
            const default_model = window.IMPACT.impact_form_defaults[field];
            if (select.find('option[value="' + default_model + '"]').length) {
                select.val(default_model);
            } else {
                select.prop('selectedIndex', 0);
            }
        });
    }

    function use_shakemap() {
        const approach_selector = $('input[name="impact_approach"]');
        if (approach_selector.length > 0) {
            return $('input[name="impact_approach"]:checked').val() === 'use_shakemap_from_usgs';
        } else {
            // in interface level 1 the approach selector doesn't exist and we always use the ShakeMap
            return true;
        }
    }

    const approaches_requiring_usgs_id = [
        'use_shakemap_from_usgs',
        'use_pnt_rup_from_usgs',
        'build_rup_from_usgs',
        'use_shakemap_fault_rup_from_usgs',
        'use_finite_fault_model_from_usgs'
    ];

    // The ShakeMap version is needed to download stations accordingly.
    const approaches_requiring_shakemap_version = approaches_requiring_usgs_id

    const retrieve_data_btn_txt_map = {
        'use_shakemap_from_usgs': {
            'initial': 'Retrieve ShakeMap data',
            'running': 'Retrieving Shakemap data (it may take more than 10 seconds)...'},
        'use_pnt_rup_from_usgs': {
            'initial': 'Retrieve rupture data',
            'running': 'Retrieving rupture data...'},
        'build_rup_from_usgs': {
            'initial': 'Build rupture',
            'running': 'Building rupture...',
            'retrieving_nodal_planes': 'Retrieving nodal planes...'},
        'use_shakemap_fault_rup_from_usgs': {
            'initial': 'Retrieve ShakeMap fault rupture',
            'running': 'Retrieving ShakeMap fault rupture...'},
        'use_finite_fault_model_from_usgs': {
            'initial': 'Retrieve finite fault model',
            'running': 'Retrieving finite fault model...'},
        'provide_rup': {
            'initial': 'Retrieve rupture data',
            'running': 'Retrieving rupture data...'},
        'provide_rup_params': {
            'initial': 'Build rupture',
            'running': 'Building rupture...'}
    }

    function require_usgs_id() {
        const approach_selector = $('input[name="impact_approach"]');
        if (approach_selector.length > 0) {
            const selected_approach = get_selected_approach();
            if (selected_approach == 'provide_rup') {
                // usgs_id is expected to be 'FromFile'
                return true;
            }
            return approaches_requiring_usgs_id.includes(selected_approach);
        } else {
            // in interface level 1 the approach selector doesn't exist and we always use the ShakeMap
            return true;
        }
    }

    function get_selected_approach() {
        const approach_selector = $('input[name="impact_approach"]');
        var selected_approach;
        if (approach_selector.length > 0) {
            selected_approach = $('input[name="impact_approach"]:checked').val();
        }
        else {
            selected_approach = 'use_shakemap_from_usgs';
        }
        return selected_approach;
    }

    function set_retrieve_data_btn_state(state) { // state can be 'initial', 'running', 'retrieving_nodal_planes'
        const approach = get_selected_approach();
        const msg = retrieve_data_btn_txt_map[approach][state];
        if (state == 'initial') {
            $('.submit_impact_get_rupture_waiting').hide();
        } else {
            $('.submit_impact_get_rupture_waiting').html('<img src="' + gem_static_url + 'img/spinner.gif" class="loading-spinner" /> ' + msg);
            $('.submit_impact_get_rupture_waiting').show();
        }
    }

    function reset_rupture_form_inputs() {
        var rupture_form_fields = [
            'lon', 'lat', 'dep', 'mag', 'aspect_ratio', 'rake', 'dip', 'strike']
        for (const field of rupture_form_fields) {
            $('input#' + field).val(window.IMPACT.impact_form_defaults[field]);
        }
        $('input#rupture_was_loaded').val('');
        // nodal planes are re-populated when loading rupture data; msrs are populated only once
        $('select#nodal_plane').empty();
        $('select#msr').val('WC1994');
        $('#rupture-map').hide();
    }

    // Called when the USGS ID or the ShakeMap version changes: everything populated by
    // retrieving the data refers to the previous event, so it is cleared and hidden
    // until the data is retrieved again (and the calculation can not be launched)
    // the truncation level depending on the magnitude, restored when unchecking "No uncertainty"
    let default_truncation_level = window.IMPACT.impact_form_defaults.truncation_level;

    function set_default_truncation_level(value) {
        default_truncation_level = value;
        // with "No uncertainty" checked the truncation level stays 0
        if (!$('input#no_uncertainty').is(':checked')) {
            $('input#truncation_level').val(value);
        }
    }

    // Show the day of the week of the local timestamp of the event (e.g. 2023-02-06 04:17:34+03:00).
    // The date is interpreted in UTC, otherwise it would be converted to the time zone of the
    // browser and the day could be wrong
    function show_local_weekday(local_timestamp) {
        const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(local_timestamp || '');
        let weekday = '';
        if (match) {
            const date = new Date(Date.UTC(+match[1], +match[2] - 1, +match[3]));
            weekday = date.toLocaleDateString('en-US', {weekday: 'long', timeZone: 'UTC'});
        }
        $('#local_weekday').text(weekday);
    }

    function invalidate_retrieved_data(reset_rupture_inputs = true) {
        if (reset_rupture_inputs) {
            reset_rupture_form_inputs();
        }
        for (const field of ['local_timestamp', 'maximum_distance', 'description']) {
            $('input#' + field).val(window.IMPACT.impact_form_defaults[field]);
        }
        show_local_weekday($('input#local_timestamp').val());
        set_default_truncation_level(window.IMPACT.impact_form_defaults.truncation_level);
        $('#time_event').val(window.IMPACT.impact_form_defaults['time_event']);
        $('#mosaic_model').empty();
        $('#trt').empty();
        $('#intensity-map').hide();
        $('#pga-map').hide();
        $('#shakemap-image-row').hide();
        // in the level 1 interface these rows are shown only after retrieving the data;
        // user inputs not depending on the event (e.g. the notes) are hidden but kept
        $('div.after_get_rupture_btn[hidden]').css('display', 'none');
        // re-enabled after retrieving the data
        $('#submit_impact_calc').prop('disabled', true);
    }

    let shakemap_versions_request = null;
    let shakemap_versions_request_id = 0;

    // Ignore late responses after the USGS ID or approach has changed.
    function invalidate_shakemap_versions_request() {
        shakemap_versions_request_id++;
        if (shakemap_versions_request) {
            shakemap_versions_request.abort();
            shakemap_versions_request = null;
        }
    }

    function set_shakemap_version_selector() {
        invalidate_shakemap_versions_request();
        const request_id = shakemap_versions_request_id;
        let shakemap_selector = $("#shakemap_version");
        shakemap_selector.empty();
        const usgs_id = ($("#usgs_id").val() || "").trim();
        if (usgs_id == '') {
            $('input#usgs_id').prop('disabled', false);
            $('input[name="impact_approach"]').prop('disabled', false);
            $('#submit_impact_get_rupture').prop('disabled', false);
            $('#getStationDataFromUsgs').prop('disabled', false);
            toggleRunCalcBtnState();
            $('.populating_shakemap_version').hide();
            return;
        }
        $('input#usgs_id').prop('disabled', true);
        $('#submit_impact_get_rupture').prop('disabled', true);
        $('#getStationDataFromUsgs').prop('disabled', true);
        $('#submit_impact_calc').prop('disabled', true);
        $('.populating_shakemap_version').show();
        $('.populating_shakemap_version').html('<img src="' + gem_static_url + 'img/spinner.gif" class="loading-spinner" /> Retrieving ShakeMap versions...');
        $('input[name="impact_approach"]').prop('disabled', true);
        var formData = new FormData();
        formData.append('usgs_id', usgs_id);
        const request = $.ajax({
            type: "POST",
            url: gem_oq_server_url + "/v1/impact_get_shakemap_versions",
            data: formData,
            processData: false,
            contentType: false,
            encode: true,
        });
        shakemap_versions_request = request;
        request.done(function (data) {
            if (request_id !== shakemap_versions_request_id ||
                    usgs_id !== ($("#usgs_id").val() || "").trim()) return;
            let shakemap_selector = $("#shakemap_version");
            shakemap_selector.empty();
            if (data.shakemap_versions_issue) {
                shakemap_selector.append($('<option>').val('error')
                    .text(data.shakemap_versions_issue));
            } else {
                if (data.shakemap_versions.length > 0) {
                    data.shakemap_versions.forEach(function (shakemap_version) {
                        var usgs_preferred = shakemap_version.id == data.usgs_preferred_version ? " (USGS preferred)" : "";
                        const label = `v${shakemap_version.number}: `
                            + shakemap_version.utc_date_time + usgs_preferred;
                        shakemap_selector.append($('<option>')
                            .val(shakemap_version.id).text(label));
                    });
                } else {
                    shakemap_selector.append('<option value="">No versions available</option>');
                }
            }
            $('#submit_impact_get_rupture').prop('disabled', false);
        }).fail(function (xhr) {
            if (request_id !== shakemap_versions_request_id ||
                    xhr.statusText === 'abort') return;
            let shakemap_selector = $("#shakemap_version");
            let err_msg = ajax_error_message(
                xhr, 'Unable to retrieve ShakeMap versions');
            shakemap_selector.empty();
            $('<option>').val('error').text(err_msg).appendTo(shakemap_selector);
            $('.populating_shakemap_version').hide();
            diaerror.show_text(false, "Error", err_msg);
        }).always(function () {
            if (request_id !== shakemap_versions_request_id) return;
            shakemap_versions_request = null;
            $('input#usgs_id').prop('disabled', false);
            $('input[name="impact_approach"]').prop('disabled', false);
            $('#getStationDataFromUsgs').prop('disabled', false);
            toggleRunCalcBtnState();
            $('.populating_shakemap_version').hide();
        });
    }

    function reset_impact_forms() {
        for (const field in window.IMPACT.impact_form_defaults) {
            var input = $('input#' + field);
            if (input.length) {
                input.val(window.IMPACT.impact_form_defaults[field]);
            }
        }
        const selectors = ['#shakemap_version', '#mosaic_model', '#trt'];
        for (const select_id of selectors) {
            let selector = $(select_id);
            selector.empty();
        }
        $('#time_event').val(window.IMPACT.impact_form_defaults['time_event']);
        refresh_correlation_options();
        $('#no_uncertainty').prop('checked', false);
        default_truncation_level = window.IMPACT.impact_form_defaults.truncation_level;
        $('#rupture-map').hide();
        $('#shakemap-image-row').hide();
    }

    function populate_nodal_plane_selector(nodal_planes) {
        const nodal_plane_selector = $('select#nodal_plane');
        nodal_plane_selector.empty();
        $.each(nodal_planes, function(key, values) {
            const optionText = `${key} (Dip: ${values.dip}, Rake: ${values.rake}, Strike: ${values.strike})`;
            const option = $('<option>')
                .val(key) // Use the key as the value
                .text(optionText) // Display the formatted text
                .data('details', values); // Attach the object as data
            nodal_plane_selector.append(option);
        });
        const nodal_plane = nodal_plane_selector.find(':selected').data('details');
        $('#rake').val(nodal_plane.rake);
        $('#dip').val(nodal_plane.dip);
        $('#strike').val(nodal_plane.strike);
    }

    function toggleRunCalcBtnState() {
        var lonValue = $('#lon').val();
        if (typeof lonValue !== 'undefined') {
            lonValue = lonValue.trim();
        }
        $('#submit_impact_calc').prop('disabled', lonValue === '');
    }

    $('input[name="impact_approach"]').change(function () {
        refresh_correlation_options();
        const selected_approach = $(this).val();
        invalidate_shakemap_versions_request();
        set_retrieve_data_btn_state('initial');
        reset_impact_forms();
        if (approaches_requiring_usgs_id.includes(selected_approach)) {
            $('.usgs_id_grp').removeClass('hidden');
        } else {
            $('.usgs_id_grp').addClass('hidden');
        }
        if (['use_shakemap_fault_rup_from_usgs', 'use_finite_fault_model_from_usgs'].includes(selected_approach)) {
            $('#rupture_from_usgs_grp').removeClass('hidden');
        } else {
            $('#rupture_from_usgs_grp').addClass('hidden');
        }
        if (selected_approach == 'provide_rup') {
            $('#upload_rupture_grp').removeClass('hidden');
            $("#usgs_id").val('FromFile');
        } else {
            $('#upload_rupture_grp').addClass('hidden');
            $('#usgs_id').val('');
        }
        if (['provide_rup_params', 'build_rup_from_usgs'].includes(selected_approach)) {
            $('#rup_params').removeClass('hidden');
            $('div#msr').removeClass('hidden');
            $('div#aspect_ratio').removeClass('hidden');
            if (selected_approach == 'provide_rup_params') {
                $('#usgs_id').val('UserProvided');
            }
        } else {
            $('#rup_params').addClass('hidden');
            $('div#msr').addClass('hidden');
            $('div#aspect_ratio').addClass('hidden');
        }
        if (selected_approach == 'build_rup_from_usgs') {
            $('div#nodal_plane').removeClass('hidden');
        } else {
            $('div#nodal_plane').addClass('hidden');
        }
        if (selected_approach == 'use_shakemap_from_usgs') {
            $('div.hidden-for-shakemap').addClass('hidden');
        } else {
            $('div.hidden-for-shakemap').removeClass('hidden');
            if (!approaches_requiring_usgs_id.includes(selected_approach)) {
                $('.usgs_id_grp').addClass('hidden');
            }
        }
        if (approaches_requiring_shakemap_version.includes(selected_approach)) {
            $('div#shakemap_version_grp').removeClass('hidden');
        } else {
            $('div#shakemap_version_grp').addClass('hidden');
        }
    });

    toggleRunCalcBtnState();

    let usgsTypingTimer = null;
    const USGS_ID_TYPING_DELAY = 500; // milliseconds

    $('select#shakemap_version').on('change', function () {
        // the nodal planes and their info depend on the USGS ID only,
        // not on the ShakeMap version, so they are kept
        invalidate_retrieved_data(get_selected_approach() !== 'build_rup_from_usgs');
    });

    $('input[name="usgs_id"]').on('input', function () {
        invalidate_shakemap_versions_request();
        clearTimeout(usgsTypingTimer);
        invalidate_retrieved_data();
        const selected_approach = get_selected_approach();
        if (approaches_requiring_shakemap_version.includes(
                selected_approach)) {
            $('#shakemap_version').empty();
            $('#submit_impact_get_rupture').prop('disabled', true);
            $('#getStationDataFromUsgs').prop('disabled', true);
            $('#submit_impact_calc').prop('disabled', true);
            $('.populating_shakemap_version').show();
            $('.populating_shakemap_version').html(
                '<img src="' + gem_static_url + 'img/spinner.gif" '
                + 'class="loading-spinner" /> Waiting to retrieve '
                + 'ShakeMap versions...');
        }
        usgsTypingTimer = setTimeout(function () {
            const selected_approach = get_selected_approach();
            if (approaches_requiring_shakemap_version.includes(selected_approach)) {
                set_shakemap_version_selector();
            }
            if (selected_approach === 'build_rup_from_usgs') {
                // retrieve nodal planes only when building rupture from USGS nodal plane solutions
                const usgs_id = ($("#usgs_id").val() || "").trim();
                if (!usgs_id) {
                    return; // guard against empty input
                }
                const formData = { usgs_id };
                $('#submit_impact_get_rupture').prop('disabled', true);
                $('input[name="impact_approach"]').prop('disabled', true);
                set_retrieve_data_btn_state('retrieving_nodal_planes');
                $.ajax({
                    type: "POST",
                    url: gem_oq_server_url + "/v1/impact_get_nodal_planes_and_info",
                    data: formData,
                    dataType: "json",
                    encode: true,
                })
                .done(function (data) {
                    if ('nodal_planes' in data && data.nodal_planes) {
                        populate_nodal_plane_selector(data.nodal_planes);
                        $('input#lon').val(data.info.lon);
                        $('input#lat').val(data.info.lat);
                        $('input#dep').val(data.info.dep);
                        $('input#mag').val(data.info.mag);
                    }
                    if ('nodal_planes_issue' in data && data.nodal_planes_issue) {
                        const nodal_plane = $('select#nodal_plane');
                        nodal_plane.empty().append(
                            $('<option>').val('').text('Unable to retrieve nodal planes')
                        );
                        diaerror.show_text(false, "Note", data.nodal_planes_issue);
                    }
                })
                .fail(function (xhr) {
                    diaerror.show_text(false, "Error", ajax_error_message(
                        xhr, "Unable to retrieve nodal planes"));
                })
                .always(function () {
                    $('#submit_impact_get_rupture').prop('disabled', false);
                    $('input[name="impact_approach"]').prop('disabled', false);
                    set_retrieve_data_btn_state('initial');
                });
            }
        }, USGS_ID_TYPING_DELAY);
    });

    $('input#no_uncertainty').on('change', function() {
        if ($(this).is(':checked')) {
            $('#number_of_ground_motion_fields').val('1');
            $('#truncation_level').val('0')
        } else {
            $('#number_of_ground_motion_fields').val(
                window.IMPACT.impact_form_defaults.number_of_ground_motion_fields);
            $('#truncation_level').val(default_truncation_level);
        }
    });

    $('input#number_of_ground_motion_fields').on('input', function() {
        if ($(this).val() != '1') {
            $('input#no_uncertainty').prop('checked', false);
        }
    });

    $('input#truncation_level').on('input', function() {
        if ($(this).val() != '0') {
            $('input#no_uncertainty').prop('checked', false);
        }
    });

    $('select#nodal_plane').change(function () {
        const nodal_plane = $(this).find(':selected').data('details');
        $('#rake').val(nodal_plane.rake);
        $('#dip').val(nodal_plane.dip);
        $('#strike').val(nodal_plane.strike);
    });

    $("#impact_get_rupture_form").submit(function (event) {
        $('#submit_impact_get_rupture').prop('disabled', true);
        $('input[name="impact_approach"]').prop('disabled', true);
        $('input#usgs_id').prop('disabled', true);
        $('select#shakemap_version').prop('disabled', true);
        $('#getStationDataFromUsgs').prop('disabled', true);
        set_retrieve_data_btn_state('running');
        var formData = new FormData();
        const selected_approach = get_selected_approach();
        formData.append('approach', selected_approach);
        formData.append('rupture_file', $('#rupture_file_input')[0].files[0]);
        const usgs_id = ($("#usgs_id").val() || "").trim();
        if (require_usgs_id() || get_selected_approach() == 'provide_rup_params') {
            // when providing rupture parameters, usgs_id is set to 'UserProvided'
            formData.append('usgs_id', usgs_id);
            if (approaches_requiring_shakemap_version.includes(selected_approach)) {
                formData.append('shakemap_version', $("#shakemap_version").val());
            }
        }
        formData.append('use_shakemap', use_shakemap());
        if (['provide_rup_params', 'build_rup_from_usgs'].includes(selected_approach)) {
            // NOTE: for...of works like array.forEach(str => {
            for (const param of ['lon', 'lat', 'dep', 'mag', 'rake', 'dip', 'strike', 'aspect_ratio']) {
                var value = $('input#' + param).val();
                if (selected_approach == 'provide_rup_params') {
                    formData.append(param, value);
                }
                else if (value != '') {
                    // 'build_rup_from_usgs' permits some params to be left blank by the user
                    // and to be populated from USGS data
                    formData.append(param, value);
                }
            }
            formData.append('msr', $("select#msr").find(':selected').val());
        }
        $.ajax({
            type: "POST",
            url: gem_oq_server_url + "/v1/calc/impact_get_rupture_data",
            data: formData,
            processData: false,
            contentType: false,
            encode: true,
        }).done(function (data) {
            // console.log(data);
            $('.after_get_rupture_btn').css('display', 'inline-block');
            $('div.after_get_rupture_btn').css('display', 'block');
            $('#lon').val(data.lon);
            toggleRunCalcBtnState();
            $('#lat').val(data.lat);
            $('#dep').val(data.dep);
            $('#mag').val(data.mag);
            $('#maximum_distance').val(data.maximum_distance);
            set_default_truncation_level(data.truncation_level);
            $('#rake').val(data.rake);
            $('#dip').val('dip' in data ? data.dip : '90');
            $('#strike').val('strike' in data ? data.strike : '0');
            $('#local_timestamp').val(data.local_timestamp);
            show_local_weekday(data.local_timestamp);
            // without a local time (e.g. for a rupture given in NRML) no
            // time_event is sent: keep the default, since jQuery leaves the
            // select empty for a value that is not among its options
            $('#time_event').val(
                data.time_event || window.IMPACT.impact_form_defaults['time_event']);
            // NOTE: due to security restrictions in web browsers, it is not possible to programmatically
            //       set a specific file in an HTML file input element using JavaScript or jQuery,
            //       therefore we can not pre-populate the rupture_file_input with the rupture_file
            //       obtained converting the USGS rupture.json, and we use a separate field referencing it
            $('#rupture_from_usgs').val(data.rupture_file);
            $('#rupture_was_loaded').val(data.rupture_was_loaded ? 'Loaded' : 'N.A.');
            var conversion_issues = [];
            if ('rupture_issue' in data) {
                conversion_issues.push(data.rupture_issue);
                $('#rupture_was_loaded').val('N.A. (conversion issue)');
            }
            if ('warning_msg' in data) {
                conversion_issues.push(data.warning_msg);
            }
            if (conversion_issues.length) {
                diaerror.show_text(false, "Note",
                    conversion_issues.join('\n\n'));
            }
            $('#mosaic_model').empty();
            $.each(data.mosaic_models, function(index, mosaic_model) {
                var mosaic_model_trts = data.trts[mosaic_model];
                const option = $('<option>').val(mosaic_model)
                    .text(mosaic_model)
                    .data('value', String(mosaic_model_trts));
                option.prop('selected', mosaic_model == data.mosaic_model);
                $('#mosaic_model').append(option);
            });
            populateTrtSelector(data.trt);
            if (data.mmi_map_png) {
                const imgElement = `<img src="data:image/jpeg;base64,${data.mmi_map_png}" alt="Intensity Map">`;
                $('#intensity-map').html(imgElement);
                $('#shakemap-image-row').show();
                $('#intensity-map').show();
            }
            else {
                if (data.rupture_png) {
                    $('#intensity-map').hide();
                }
                else {
                    $('#intensity-map').html('<p>No intensity map available</p>');
                }
            }
            if (data.pga_map_png) {
                const imgElement = `<img src="data:image/jpeg;base64,${data.pga_map_png}" alt="PGA Map">`;
                $('#pga-map').html(imgElement);
                $('#shakemap-image-row').show();
                $('#pga-map').show();
            }
            else {
                if (data.rupture_png) {
                    $('#pga-map').hide();
                }
                else {
                    $('#pga-map').html('<p>No PGA map available</p>');
                }
            }
            if (data.rupture_png) {
                const imgElement = `<img src="data:image/jpeg;base64,${data.rupture_png}" alt="Rupture">`;
                $('#rupture-map').html(imgElement);
                $('#rupture-image-row').show();
                $('#rupture-map').show();
            }
            else {
                if (data.pga_map_png || data.mmi_map_png) {
                    $('#rupture-map').hide();
                }
                else {
                    $('#rupture-map').html('<p>No rupture image available</p>');
                }
            }
            var desc = '';
            if (data.title) {
                desc += data.title;
            }
            else {
                desc += 'M ' + data.mag + ' (' + data.lon + ', ' + data.lat + ')';
            }
            $('#description').val(desc);
        }).fail(function (xhr) {
            var resp = parse_ajax_error(xhr);
            if ("invalid_inputs" in resp) {
                for (var i = 0; i < resp.invalid_inputs.length; i++) {
                    var input_id = resp.invalid_inputs[i];
                    $("input#" + input_id).css("background-color", "#F2DEDE");
                }
            }
            var err_msg = resp.error_msg || ajax_error_message(
                xhr, "Unable to retrieve rupture data");
            diaerror.show_text(false, "Error", err_msg);
            $('#intensity-map').hide();
            $('#pga-map').hide();
            // $('#rupture_png').hide();
            $('#shakemap-image-row').hide();
        }).always(function (data) {
            $('#submit_impact_get_rupture').prop('disabled', false);
            $('input[name="impact_approach"]').prop('disabled', false);
            $('input#usgs_id').prop('disabled', false);
            $('select#shakemap_version').prop('disabled', false);
            $('#getStationDataFromUsgs').prop('disabled', false);
            set_retrieve_data_btn_state('initial');
            // $('.submit_impact_get_rupture_waiting').hide();
        });
        event.preventDefault();
    });

    $("#getStationDataFromUsgs").click(function () {
        $('input#usgs_id').prop('disabled', true);
        $('select#shakemap_version').prop('disabled', true);
        $('#submit_impact_calc').prop('disabled', true);
        $('#get_stations_from_usgs_waiting').show();
        $('#getStationDataFromUsgs').prop('disabled', true);
        $('#get_stations_from_usgs_waiting').html('<img src="' + gem_static_url + 'img/spinner.gif" class="loading-spinner" /> Loading...');
        $('input[name="impact_approach"]').prop('disabled', true);
        $('#station_data_file_loaded').val('');
        var formData = new FormData();
        const usgs_id = ($("#usgs_id").val() || "").trim();
        formData.append('usgs_id', usgs_id);
        const shakemap_version = $("#shakemap_version").val();
        if (shakemap_version) {
            formData.append('shakemap_version', shakemap_version);
        }
        $.ajax({
            type: "POST",
            url: gem_oq_server_url + "/v1/impact_get_stations_from_usgs",
            data: formData,
            processData: false,
            contentType: false,
            encode: true,
        }).done(function (data) {
            // NOTE: these are stations downloaded from the USGS and not those uploaded by the user
            $('#station_data_file_from_usgs').val(data.station_data_file);
            if (data.station_data_issue) {
                $('#station_data_file_loaded').val('N.A. (conversion issue)');
                diaerror.show_text(false, "Note", data.station_data_issue);
            } else {
                $('#station_data_file_loaded').val(data.station_data_file ? data.n_stations + ' stations were loaded' : 'N.A.');
            }
        }).fail(function (xhr) {
            $('#station_data_file_loaded').val('');
            var err_msg = ajax_error_message(
                xhr, "Unable to retrieve station data from USGS");
            diaerror.show_text(false, "Error", err_msg);
        }).always(function () {
            toggleRunCalcBtnState();
            $('#getStationDataFromUsgs').prop('disabled', false);
            $('#get_stations_from_usgs_waiting').hide();
            $('input[name="impact_approach"]').prop('disabled', false);
            $('input#usgs_id').prop('disabled', false);
            $('select#shakemap_version').prop('disabled', false);
        });
    });

    $('#mosaic_model').change(function() {
        populateTrtSelector();
    });
    $('#clearRuptureFile').click(function() {
        $('#rupture_file_input').val('');
    });
    $('#clearStationDataFile').click(function() {
        $('#station_data_file_input').val('');
    });
    $('#clearStationDataFromUsgs').click(function() {
        $('#station_data_file_from_usgs').val('');
        $('#station_data_file_loaded').val('');
        $('#station_data_file').val('');
    });
    $("#impact_run_form > input").click(function() {
        $(this).css("background-color", "white");
    });
    $("#impact_run_form").submit(function (event) {
        $('.submit_impact_calc_waiting').show();
        $('#submit_impact_calc').prop('disabled', true);
        $('.submit_impact_calc_waiting').html('<img src="' + gem_static_url + 'img/spinner.gif" class="loading-spinner" /> Processing...');
        var formData = new FormData();
        const selected_approach = get_selected_approach();
        formData.append('approach', selected_approach);
        if (selected_approach == 'build_rup_from_usgs') {
            const nodal_plane = $('select#nodal_plane').val();
            if (nodal_plane) {
                formData.append('nodal_plane', nodal_plane);
            }
        }
        formData.append('rupture_from_usgs', $('#rupture_from_usgs').val());
        formData.append('rupture_was_loaded', $('#rupture_was_loaded').val() == 'Loaded');
        formData.append('rupture_file', $('#rupture_file_input')[0].files[0]);
        formData.append('usgs_id', $("#usgs_id").val());
        if (approaches_requiring_shakemap_version.includes(selected_approach)) {
            formData.append('shakemap_version', $("#shakemap_version").val());
        }
        formData.append('use_shakemap', use_shakemap());
        formData.append('lon', $("#lon").val());
        formData.append('lat', $("#lat").val());
        formData.append('dep', $("#dep").val());
        formData.append('mag', $("#mag").val());
        formData.append('aspect_ratio', $("input#aspect_ratio").val());
        formData.append('rake', $("#rake").val());
        formData.append('dip', $("#dip").val());
        formData.append('strike', $("#strike").val());
        formData.append('time_event', $("#time_event").val());
        formData.append('maximum_distance', $("#maximum_distance").val());
        formData.append('mosaic_model', $('#mosaic_model').val());
        formData.append('trt', $('#trt').val());
        formData.append('truncation_level', $('#truncation_level').val());
        formData.append('number_of_ground_motion_fields',
                        $('#number_of_ground_motion_fields').val());
        formData.append('asset_hazard_distance', $('#asset_hazard_distance').val());
        formData.append('region_grid_spacing', $('#region_grid_spacing').val());
        formData.append('ses_seed', $('#ses_seed').val());
        correlation_fields.forEach(function (field) {
            formData.append(field, $('#' + field).val());
        });
        formData.append('station_data_file_from_usgs', $('#station_data_file_from_usgs').val());
        formData.append('local_timestamp', $("#local_timestamp").val());
        formData.append('station_data_file', $('#station_data_file_input')[0].files[0]);
        formData.append('maximum_distance_stations', $("#maximum_distance_stations").val());
        const msr_selector = $("select#msr");
        if (msr_selector.length && msr_selector.is(":has(option)")) {
            formData.append('msr', msr_selector.find(':selected').val());
        }
        formData.append('description', $('#description').val());
        formData.append('notes', $('#notes').val());
        formData.append('make_impact_reports', $('#make_impact_reports').is(':checked'));
        $.ajax({
            type: "POST",
            url: gem_oq_server_url + "/v1/calc/impact_run",
            data: formData,
            processData: false,
            contentType: false,
            encode: true
        }).done(function (data) {
            // console.log(data);
        }).fail(function (xhr) {
            var resp = parse_ajax_error(xhr);
            if ("invalid_inputs" in resp) {
                for (var i = 0; i < resp.invalid_inputs.length; i++) {
                    var input_id = resp.invalid_inputs[i];
                    $("input#" + input_id + ", select#" + input_id)
                        .css("background-color", "#F2DEDE");
                }
            }
            var err_msg = resp.error_msg || ajax_error_message(
                xhr, "Unable to start impact calculation");
            diaerror.show_text(false, "Error", err_msg);
        }).always(function () {
            $('#submit_impact_calc').prop('disabled', false);
            $('#submit_impact_calc').text('Launch impact calculation');
            $('.submit_impact_calc_waiting').hide();
        });
        event.preventDefault();
    });
    $("#impact_run_form > input").click(function() {
        $(this).css("background-color", "white");
    });
    refresh_correlation_options();
    // NB: this also enables the approach radios, which are disabled in the
    // template so that they cannot be changed before the handlers are bound
    set_shakemap_version_selector();
}
