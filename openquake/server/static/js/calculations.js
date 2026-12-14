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
var refresh_calcs;
var calc_page = 0;
var calc_page_size = window.calc_list_page_size || 10;
var calc_total = 0;
// whether any job has a tag; updated by refresh_tag_selector and used
// by render to hide the Tags column when there is nothing to show
var any_tagged_job = true;

var Calculation = Backbone.Model.extend({
    defaults: {
        map: null,
        layers: []
    }
});

var Calculations = Backbone.Collection.extend({
    model: Calculation,
    url: gem_oq_server_url + "/v1/calc/list"
});
var calculations = new Calculations();

var CalculationTable = Backbone.View.extend({
    /* the html element where the table is rendered */
    el: $('#my-calculations'),

    logXhr: null,
    logTimeout: null,
    logLines: 0,
    logLinesAll: 0,
    logIsNew: false,

    initialize: function (options) {
        /* whatever happens to any calculation, re-render the table */
        _.bindAll(this, 'render');
        this.calculations = options.calculations;
        this.calculations.on('reset add remove', this.render);

        /* if false, it prevents the table to be refreshed */
        this.can_be_rendered = true;
        this.table_html = null;

        this.render();
    },

    events: {
        "click .btn-abort": "confirm_abort_calculation",
        "click .btn-share": "confirm_share_calculation",
        "click .btn-unshare": "confirm_unshare_calculation",
        "click .btn-remove": "confirm_remove_calculation",
        "click .btn-traceback": "show_traceback",
        "click .btn-log": "show_log",
        "click .btn-file": "on_run_risk_clicked",
        "change .btn-file input": "on_run_risk_queued",
        "click .calc-page-first": "first_page",
        "click .calc-page-prev": "previous_page",
        "click .calc-page-next": "next_page",
        "click .calc-page-last": "last_page"
    },

    /* When an input dialog is opened, it is very important to not re-render the table */
    on_run_risk_clicked: function (e) {
        /* if a file input dialog has been opened do not refresh the calc table */
        this.can_be_rendered = false;
        var view = this;
        var enable = function () { view.can_be_rendered = true; };
        // if the dialog is cancelled there is no change event, so the table
        // would never be refreshed again: recent browsers fire a cancel
        // event, the others give the focus back to the window when the
        // dialog is closed (in that case wait, since a change event can
        // follow the focus and must find the table still frozen)
        $(e.currentTarget).find('input[type=file]').one('cancel', enable);
        $(window).one('focus', function () { setTimeout(enable, 1000); });
    },

    on_run_risk_queued: function (e) {
        this.can_be_rendered = true;
    },

    confirm_share_calculation: function(e) {
        this.confirm_modify_calculation(e, 'share');
    },

    confirm_unshare_calculation: function(e) {
        this.confirm_modify_calculation(e, 'unshare');
    },

    confirm_remove_calculation: function(e) {
        this.confirm_modify_calculation(e, 'remove');
    },

    confirm_abort_calculation: function(e) {
        this.confirm_modify_calculation(e, 'abort');
    },

    confirm_modify_calculation: function (e, action) {
        e.preventDefault();
        const calc_id = $(e.target).attr('data-calc-id');
        // the description is user-provided text: escape it, since the
        // modal body is set with innerHTML
        const calc_desc = $(e.target).attr('data-calc-desc');

        showConfirmationModal({
            title: capitalizeFirstLetter(action) + ' calculation',
            body: `Are you sure you want to ${action} calculation ${_.escape(calc_id)}?<br><em>"${_.escape(calc_desc)}"</em>`,
            confirmText: `Yes, ${action}`,
            confirmAction: () => this.modify_calculation(e, action)
        });
    },

    modify_calculation: function(e, action) {  // e.g. remove, share or abort
        const action_ing = action.endsWith("e") ? action.slice(0, -1) + "ing" : action + "ing";
        const action_ed = action.endsWith("e") ? action + "d" : action + "ed";
        e.preventDefault();
        var calc_id = $(e.target).attr('data-calc-id');
        var calc_desc = $(e.target).attr('data-calc-desc');
        var view = this;
        diaerror.show(false, capitalizeFirstLetter(action_ing) + " calculation " + calc_id, "...");

        var hide_or_back = (function (e) {
            this.conf_hide = $('#confirmDialog' + calc_id).hide();
            this.back_conf_hide = $('.back_confirmDialog' + calc_id).hide();
        })();

        var myXhr = $.ajax({url: gem_oq_server_url + "/v1/calc/" + calc_id + "/" + action,
                            type: "POST",
                            error: function (jqXHR, textStatus, errorThrown) {
                                // any error, not only 403, must replace the
                                // "..." of the dialog; the body may not be JSON
                                diaerror.show_text(false, "Error", xhr_error_message(
                                    jqXHR, 'Unable to ' + action + ' calculation ' + calc_id));
                            },
                            success: function (data, textStatus, jqXHR) {
                                if(data.error) {
                                    diaerror.show_text(false, "Error", data.error);
                                } else {
                                    diaerror.show(false, "Calculation " + action_ed, 'Calculation ' + _.escape(calc_id) + ' "' + _.escape(calc_desc) + '" has been ' + action_ed);
                                    if (action == 'abort') {
                                        view.calculations.remove([view.calculations.get(calc_id)]);
                                    }
                                    fetch_calc_page();
                                }
                            }});
    },

    show_traceback: function (e) {
        e.preventDefault();
        var calc_id = $(e.target).attr('data-calc-id');
        var myXhr = $.ajax({url: gem_oq_server_url + "/v1/calc/" + calc_id + "/traceback",
                            error: function (jqXHR, textStatus, errorThrown) {
                                if (jqXHR.status == 404) {
                                    diaerror.show(false, "Calculation " + calc_id + " not found.");
                                }
                                else {
                                    diaerror.show(false, "Error retrieving traceback for calculation " + calc_id, textStatus);
                                }
                                // alert("Error: " + textStatus);
                            },
                            success: function (data, textStatus, jqXHR) {
                                if (data.length == 0) {
                                    diaerror.show(true, "Traceback not found for calculation " + calc_id, []);
                                }
                                else {
                                    var out = "";
                                    var ct = 0;
                                    for (var s in data) {
                                        if (data[s] == "")
                                            continue;
                                        out += '<p ' + (ct % 2 == 1 ? 'style="background-color: #ffffff;"' : '') + '>' + _.escape(data[s]) + '</p>';
                                        ct++;
                                    }
                                    diaerror.show(true, "Traceback of calculation " + calc_id, out);
                                }
                                // alert("Success: " + textStatus);
                            }});
    },

    _show_log_priv: function (is_new, calc_id, is_running, from) {
        var was_running = is_running;

        // TO CHECK hide_log method enable console.log and take a look
        // console.log("_show_log_priv: begin");
        if (this.logXhr != null) {
            this.logXhr.abort();
            this.logXhr = null;
        }
        if (is_new) {
            if (this.logTimeout != null) {
                window.clearTimeout(this.logTimeout);
                this.logTimeout = null;
            }
        }
        var obj = this;

        this.logXhr = $.ajax({url: gem_oq_server_url + "/v1/calc/" + calc_id + "/log/" + from + ":",
                                error: function (jqXHR, textStatus, errorThrown) {
                                    if (jqXHR.status == 404) {
                                        diaerror.show(true, "Log of calculation " + calc_id + " not found.");
                                    }
                                    else {
                                        diaerror.show(true, "Error retrieving log for calculation " + calc_id, textStatus);
                                    }
                                    obj.logIsNew = false;
                                },
                                success: function (data, textStatus, jqXHR) {
                                    var delay = 250;

                                    if (is_new) {
                                        obj.logLines = 0;
                                        obj.logLinesAll = 0;
                                    }
                                    else {
                                        // if data is empty check if job is still running
                                        if (is_running) {
                                            if (data.length == 0) {
                                                var ajax, status;

                                                delay = 1000;

                                                ajax = $.ajax({url: gem_oq_server_url + "/v1/calc/" + calc_id + "/status",
                                                                async: false}).done(function (data) { status = data.is_running; });
                                                if (status !== true) {
                                                    is_running = false;
                                                }
                                            }
                                        }
                                    }
                                    var out = "";

                                    for (s in data) {
                                        if (data[s] == "") {
                                            obj.logLinesAll++;
                                            continue;
                                        }
                                        out += '<p ' + (obj.logLines % 2 == 1 ? 'style="background-color: #ffffff;"' : '') + '>' + htmlEscape(data[s]) + '</p>';
                                        obj.logLines++;
                                        obj.logLinesAll++;
                                    }

                                    var title;
                                    if (is_running) {
                                        var dt;
                                        dt = new Date();
                                        title = "Log of calculation " + calc_id + " - " + dt.toString();
                                    }
                                    else if (was_running != is_running) {
                                        title = "Log of calculation " + calc_id + " - finished";
                                    }
                                    else {
                                        title = "Log of calculation " + calc_id;
                                    }

                                    if (obj.logIsNew) {
                                        diaerror.show(true, title, out);
                                    }
                                    else {
                                        diaerror.append(title, out);
                                    }
                                    if ($("#diaerror_scroll_enabled").prop( "checked" ) || was_running == false) {
                                        diaerror.scroll_to_bottom($('.modal-body', diaerror.getdiv()));
                                    }

                                    if (is_running) {
                                        function log_update(obj)
                                        {
                                            obj._show_log_priv(false, obj.logId, true, obj.logLinesAll);
                                        }

                                        obj.logTimeout = window.setTimeout(log_update, delay, obj);
                                    }
                                    else {
                                        $('#diaerror_scroll_enabled_box').hide();
                                    }

                                    obj.logIsNew = false;
                                }});
    },

    show_log: function (e) {
        e.preventDefault();
        var calc_id = $(e.target).attr('data-calc-id');
        var is_running = ($(e.target).attr('is-running') == "true");

        this.logId = calc_id;
        this.logIsNew = true;

        if (is_running)
            $('#diaerror_scroll_enabled_box', diaerror.getdiv()).show();
        else
            $('#diaerror_scroll_enabled_box', diaerror.getdiv()).hide();

        this._show_log_priv(true, calc_id, is_running, "0");
    },

    hide_log: function (e) {
        if (this.logTimeout != null) {
            window.clearTimeout(this.logTimeout);
            this.logTimeout = null;
        }
        if (this.logXhr != null) {
            this.logXhr.abort();
            this.logXhr = null;
        }
        $('#diaerror_scroll_enabled_box').hide();
    },

    first_page: function (e) {
        e.preventDefault();
        if (calc_page > 0) {
            calc_page = 0;
            fetch_calc_page();
        }
    },

    previous_page: function (e) {
        e.preventDefault();
        if (calc_page > 0) {
            calc_page--;
            fetch_calc_page();
        }
    },

    next_page: function (e) {
        e.preventDefault();
        if ((calc_page + 1) * calc_page_size < calc_total) {
            calc_page++;
            fetch_calc_page();
        }
    },

    last_page: function (e) {
        e.preventDefault();
        var last_page = Math.max(0, Math.ceil(
            calc_total / calc_page_size) - 1);
        if (calc_page < last_page) {
            calc_page = last_page;
            fetch_calc_page();
        }
    },

    render_pagination: function () {
        var pages = Math.max(1, Math.ceil(calc_total / calc_page_size));
        var last_page = pages - 1;
        var html = '<div class="pagination">';
        html += '<button class="btn calc-page-first" ';
        html += calc_page == 0 ? 'disabled>First</button>' : '>First</button>';
        html += ' <button class="btn calc-page-prev" ';
        html += calc_page == 0 ? 'disabled>Previous</button>' : '>Previous</button>';
        html += ' <span>Page ' + (calc_page + 1) + ' of ' + pages + '</span> ';
        html += '<button class="btn calc-page-next" ';
        html += calc_page >= last_page ?
            'disabled>Next</button>' : '>Next</button>';
        html += ' <button class="btn calc-page-last" ';
        html += calc_page >= last_page ?
            'disabled>Last</button>' : '>Last</button>';
        html += '</div>';
        this.$el.append(html);
    },

    render: function () {
        if (!this.can_be_rendered) return;
        if (this.calculations.models.length === 0) {
            this.$el.html(
                '<div class="alert alert-info">No calculations found</div>'
            );
            this.table_html = null;
            this.$el.find('.pagination').remove();
            this.render_pagination();
            return;
        }
        var table_html = _.template(
            $('#calculation-table-template').html(), {
                calculations: this.calculations.models
            });
        // Keep row nodes stable across unchanged polls so a refresh cannot
        // detach an action link while the user is clicking it.
        if (table_html !== this.table_html) {
            this.$el.html(table_html);
            this.table_html = table_html;
        }
        // the template always draws the Tags column, so re-apply the
        // visibility after each render
        this.$el.find('.tag-column-table').toggle(any_tagged_job);
        this.$el.find('.pagination').remove();
        this.render_pagination();
    }
});
var calculation_table = new CalculationTable({ calculations: calculations });
$(document).on('errorDialog:hidden', function () {
    calculation_table.hide_log();
});

function setTimer() {
    closeTimer();
    refresh_calcs = setInterval(function () {
        refresh_tag_selector();
        populate_filter_dropdowns();
        fetch_calc_page();
    }, 3000);
}

function closeTimer() {
    refresh_calcs = clearInterval(refresh_calcs);
}

function get_calc_list_params() {
    var params = {
        limit: calc_page_size,
        offset: calc_page * calc_page_size,
        relevant_only: '1'
    };
    if ($('input#list_preferred_only').is(':checked')) {
        params.preferred_only = '1';
    }
    var filter_by_tag = $('select#tag_selector').val();
    if (filter_by_tag) {
        params.filter_by_tag = filter_by_tag;
    }
    var search = $('input#search_input').val().trim();
    if (search) {
        params.search = search;
    }
    var calc_mode = $('select#calc_mode_selector').val();
    if (calc_mode) {
        params.calculation_mode = calc_mode;
    }
    var status = $('select#status_selector').val();
    if (status) {
        params.status = status;
    }

    return params;
}

// the pending requests of the calculation list: a new request aborts the
// previous one, so that a slow reply (e.g. for the page shown before) cannot
// arrive later and overwrite the newer one
var calc_list_xhr = null;
var calc_count_xhr = null;

function fetch_calc_count() {
    var params = get_calc_list_params();
    delete params.limit;
    delete params.offset;
    params.count_only = '1';
    if (calc_count_xhr) {
        calc_count_xhr.abort();
    }
    calc_count_xhr = $.getJSON(gem_oq_server_url + "/v1/calc/list/count?" +
              $.param(params), function (count) {
        calc_total = count;
        var last_page = Math.max(0, Math.ceil(
            calc_total / calc_page_size) - 1);
        if (calc_page > last_page) {
            calc_page = last_page;
            fetch_calc_page();
        } else {
            calculation_table.render();
        }
    });
}

function fetch_calc_page() {
    var params = get_calc_list_params();
    calculations.url = gem_oq_server_url + "/v1/calc/list?" +
        $.param(params);
    if (calc_list_xhr) {
        calc_list_xhr.abort();
    }
    calc_list_xhr = calculations.fetch({reset: true});
    fetch_calc_count();
}

function set_calc_list_params() {
    calc_page = 0;
    fetch_calc_page();
}

function refresh_tag_selector() {
    if (!$('#tag_selector').length) return;
    $.getJSON(gem_oq_server_url + '/v1/calc/list_tags', function(resp) {
        any_tagged_job = resp.any_tagged_job;
        $("div#tag-filters").toggle(resp.tags.length > 0);
        $(".tag-column-table").toggle(any_tagged_job);
        const tag_selector = $('#tag_selector');
        const selected_tag = tag_selector.val();
        tag_selector.empty();
        tag_selector.append('<option value="">All tags</option>');
        $.each(resp.tags, function(_, tag) {
            tag_selector.append($('<option>').val(tag).text(tag));
        });
        // Try to restore previous selection if still available
        if (selected_tag && resp.tags.includes(selected_tag)) {
            tag_selector.val(selected_tag);
        }
    }).fail(function(jqXHR, textStatus, errorThrown) {
        console.error('Error fetching tags:', textStatus, errorThrown);
    });
}

$('input#list_preferred_only').change(function() {
    set_calc_list_params();

});

$('select#tag_selector').change(function() {
    set_calc_list_params();
});

var search_timeout = null;
$('input#search_input').on('input', function() {
    if (search_timeout) window.clearTimeout(search_timeout);
    search_timeout = window.setTimeout(function() {
        calc_page = 0;
        fetch_calc_page();
    }, 300);
});

$('select#calc_mode_selector').change(function() {
    set_calc_list_params();
});
$('select#status_selector').change(function() {
    set_calc_list_params();
});

// Rebuild the options of a filter <select> only if they changed, so that
// the periodic refresh does not close a dropdown the user is browsing.
// The current selection is kept even if no longer present in the DB,
// otherwise the filter would be silently reset to "all".
function update_filter_select($sel, values) {
    var selected = $sel.val();
    if (selected && !values.includes(selected)) {
        values = values.concat([selected]);
    }
    var current = $sel.find('option').map(function() {
        return this.value;
    }).get().slice(1);  // skip the "all" option
    if (current.join('\n') === values.join('\n')) {
        return;
    }
    $sel.empty().append('<option value="">all</option>');
    $.each(values, function(_, v) {
        $sel.append($('<option>').val(v).text(v));
    });
    $sel.val(selected);
}

function populate_filter_dropdowns() {
    $.getJSON(gem_oq_server_url + "/v1/calc/list_filter_values",
              function(resp) {
        update_filter_select($('select#calc_mode_selector'),
                             resp.calculation_modes);
        update_filter_select($('select#status_selector'), resp.statuses);
    }).fail(function(jqXHR, textStatus, errorThrown) {
        console.error('Error fetching filter values:', textStatus,
                      errorThrown);
    });
}

populate_filter_dropdowns();
