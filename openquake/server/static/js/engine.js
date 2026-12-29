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

if (window.application_mode === 'AELO') {
    window.AELO = window.AELO || {};
    window.AELO.site_classes = {};
    window.AELO.site_classes_error = '';
}
else if (window.application_mode === 'IMPACT') {
    window.IMPACT = window.IMPACT || {};
    window.IMPACT.impact_form_defaults = {};
}

(function ($, Backbone, _) {
    /* classic event management */
    $(document).ready(
        function () {
            refresh_tag_selector();
            set_calc_list_params();
            setTimer();

            if (!disable_version_warning) {
                $.ajax({url: gem_oq_server_url + "/v1/engine_latest_version",
                              async: true}).done(function (data) {
                                  /* None is returned in case of an error,
                                      but we don't care about errors here */
                                  if(data && data != 'None') {
                                      $('#new-release-box').text(data).show()
                                  }
                              });
            }

            /* XXX. Reset the input file value to ensure the change event
               will be always triggered */
            $(document).on("click", 'input[name=archive]',
                           function (e) { this.value = null; });
            $(document).on("change", 'input[name=archive]',
                           function (e) {
                               dialog.show('Uploading calculation', true);
                               var input = $(e.target);
                               var form = input.parents('form')[0];

                               $.ajax(
                                   {
                                    url: form.action,
                                    type: 'POST',
                                    // send the form as it is, including
                                    // the files; the browser sets the
                                    // multipart content type
                                    data: new FormData(form),
                                    processData: false,
                                    contentType: false,
                                    xhr: function () {  // custom xhr to add progress bar management
                                        var myXhr = $.ajaxSettings.xhr();
                                        if(myXhr.upload){ // if upload property exists
                                            myXhr.upload.addEventListener('progress', progressHandlingFunction, false);
                                        }
                                        return myXhr;
                                    },
                                    success: function (data) {
                                        calculations.add(new Calculation(data), {at: 0});
                                    },
                                    error: function (xhr) {
                                        dialog.hide();
                                        // the body is not JSON for errors like
                                        // 413 or 502, and when it is JSON the
                                        // traceback is a list of lines in it
                                        var data = null;
                                        try {
                                            data = JSON.parse(xhr.responseText);
                                        } catch (err) {
                                            data = null;
                                        }
                                        var lines = Array.isArray(data) ? data : (data && data.traceback);
                                        if (!Array.isArray(lines)) {
                                            diaerror.show_text(false, "Calculation not accepted", xhr_error_message(
                                                xhr, 'Unable to run the calculation'));
                                            return;
                                        }
                                        var s, out = $('<div>');
                                        var ct = 0;
                                        for (s in lines) {
                                            if (lines[s] == "")
                                                continue;
                                            const line = $('<p>').text(lines[s]);
                                            if (ct % 2 == 1) {
                                                line.css(
                                                    'background-color',
                                                    '#ffffff');
                                            }
                                            out.append(line);
                                            ct++;
                                        }
                                        diaerror.show(false, "Calculation not accepted: traceback", out);
                                    }});
                           });

            if (window.application_mode === 'AELO') {
                $.ajax({
                    url:  gem_oq_server_url + "/v1/aelo_site_classes",
                    method: "GET",
                    dataType: "json",
                    success: function(data) {
                        window.AELO.site_classes = data;
                        window.AELO.site_classes_error = '';
                        $('#asce_version').trigger('change');
                    },
                    error: function(xhr, status, error) {
                        console.error("Error loading site classes:", error);
                        window.AELO.site_classes_error =
                            'Unable to load site classes. ' +
                            'Reload the page to try again.';
                        $('#asce_version').trigger('change');
                    }
                });
                initAeloForm();
            } else if (window.application_mode === 'IMPACT') {
                $.ajax({
                    url:  gem_oq_server_url + "/v1/get_impact_form_defaults",
                    method: "GET",
                    dataType: "json",
                    success: function(data) {
                        window.IMPACT.impact_form_defaults = data;
                        initImpactForm();
                    },
                    error: function(xhr, status, error) {
                        console.error("Error loading impact_from_defaults:", error);
                    }
                });
            }
        });
})($, Backbone, _, gem_oq_server_url);
