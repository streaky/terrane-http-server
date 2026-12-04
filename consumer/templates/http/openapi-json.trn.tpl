
{% if data.has-paths %}private function append-openapi-member string; members string, entry string
    if members == ''
        return entry
    return members + ',' + entry

private function render-openapi string; {{ data.parameters }}
    paths string = ''
{{ data.paths-source }}    return {{ data.document-start }} + paths + {{ data.document-end }}

private function mounted-openapi-json string; app ref application
    return render-openapi; {{ data.active-arguments }}

public function openapi-json string;
    return render-openapi; {{ data.all-arguments }}
{% else %}public function openapi-json string;
    return {{ data.document-start }} + {{ data.document-end }}

private function mounted-openapi-json string; _app ref application
    return openapi-json;
{% endif %}
{% if data.has-automatic-schema %}private function automatic-openapi-json string;
{% if data.has-paths %}    return render-openapi; {{ data.automatic-arguments }}
{% else %}    return openapi-json;
{% endif %}
{% endif %}

public function publish-openapi application; app application
    schema = mounted-openapi-json; app
    return app.mount-openapi; '/', move schema
